"""Fi.Fields regression checks.

A Field is a public room its creator shapes: the creator signs the record and
hosts it while online; when they are away the online member with the lowest nID
looks after it as caretaker.  These checks pin the parts that would silently
break that promise:

  * the creator's signature and the field-id binding;
  * published listings that still verify but never leak a password key;
  * the creator-first election and the caretaker failover;
  * the channel list only the creator may extend;
  * joining, leaving and restoring a field through the server service;
  * the Fields tab and its separation from Fi.Servers.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_fields.py
"""
from __future__ import annotations

import asyncio
import base64
import os
import sys
import tempfile
import types
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, HERE)

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from PyQt6.QtCore import Qt  # noqa: E402
from PyQt6.QtGui import QColor, QImage  # noqa: E402
from PyQt6.QtWidgets import QApplication, QFileDialog, QLabel, QMessageBox  # noqa: E402

from finet.core.account import Account  # noqa: E402
from finet.core import transport_crypto as tcrypto  # noqa: E402
from finet.core.e2ee import public_key_b64  # noqa: E402
from finet.core.identity import (  # noqa: E402
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network.node import PROTOCOL_SERVER, FinetNode, PeerConnection  # noqa: E402
from finet.network.protocols import field as field_proto  # noqa: E402
from finet.network.protocols import server as srv_proto  # noqa: E402
from finet.services.field_service import FieldService  # noqa: E402
from finet.services.server_service import ServerService  # noqa: E402
from finet.ui.fields import FieldsView, STORE_PX, _encode_square, field_pixmap  # noqa: E402
from finet.ui.servers import ServerWindow, ServersView  # noqa: E402
from finet.ui import i18n  # noqa: E402

failed = 0
total = 0


def check(cond: bool, msg: str, detail: str = "") -> bool:
    global failed, total
    total += 1
    if cond:
        print(f"  [ok] {msg}")
    else:
        failed += 1
        suffix = f" :: {detail}" if detail else ""
        print(f"  [FAIL] {msg}{suffix}")
    return bool(cond)


class AdvancingClock:
    """Internet time for the cooldown: each look is five hours later.

    The service must never read the device clock, so every test that creates
    more than one Field supplies its own source instead of the network.
    """

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        value = self.now
        self.now += 5 * 60 * 60
        return value


def make_account(name: str) -> Account:
    seed, salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    return Account(
        name=name, password_hash="x", password_salt=salt, color="#ffffff",
        n_font="Verdana", m_font="Verdana", nid=generate_nid(seed),
        linklocal=generate_linklocal(seed), identity_salt=salt,
        peer_pub=pub.hex(), peer_priv_enc=priv.hex(), snpid=generate_snpid(seed),
        ecdh_pub=public_key_b64(priv),
    )


class FakeSignal:
    def __init__(self) -> None:
        self._slots: list = []

    def connect(self, slot) -> None:
        self._slots.append(slot)

    def emit(self, *args) -> None:
        for slot in list(self._slots):
            slot(*args)


class FakeNetwork:
    def __init__(self) -> None:
        self.fields_changed = FakeSignal()
        self.field_roles_changed = FakeSignal()
        self.servers_restored = FakeSignal()
        self.public_servers_changed = FakeSignal()
        self.chat_states_ready = FakeSignal()
        self.chat_unread_changed = FakeSignal()
        self.submitted: list = []

    def submit(self, cmd) -> None:
        self.submitted.append(cmd)


def ops(net: FakeNetwork, name: str) -> list:
    return [cmd for cmd in net.submitted if cmd.get("op") == name]


def make_field(account: Account, name: str, password: str = "") -> tuple[dict, str]:
    """A signed record as FieldService would build it."""
    private, public = tcrypto.signing_keypair(b"field-test-material")
    field_id, nonce = field_proto.generate_field_id(account.nid)
    protected = bool(password)
    salt = field_proto.generate_field_salt() if protected else ""
    if protected:
        room_key = field_proto.derive_field_key(password, salt, field_id)
    else:
        room_key = srv_proto.generate_room_key()
    record = {
        "field_id": field_id,
        "name": name,
        "avatar": "",
        "creator": {"nid": account.nid, "name": account.name, "sign_pub": public},
        "protected": protected,
        "salt": salt,
        "room_key": "" if protected else room_key,
        "key_check": field_proto.field_key_check(room_key),
        "created_ts": 1.0,
        "nonce": nonce,
        "ts": 1.0,
    }
    signed = field_proto.sign_field(private, record)
    return signed, room_key


# ── the signed record ───────────────────────────────────────────────────────
def test_record_signature_and_id_binding() -> None:
    print("\n-- field record: creator signature and id binding --")
    account = make_account("creator")
    signed, _key = make_field(account, "Common Room")
    check(field_proto.verify_field(signed), "a creator-signed record verifies")

    tampered = dict(signed, name="Somebody Else's Room")
    check(not field_proto.verify_field(tampered), "renaming a record breaks the signature")

    rekeyed = dict(signed, room_key="ab" * 32)
    check(not field_proto.verify_field(rekeyed), "swapping the room key breaks the signature")

    foreign_nonce = dict(signed, nonce="00" * 16)
    check(
        not field_proto.verify_field(foreign_nonce),
        "the field id is bound to the creator and nonce",
    )

    other = make_account("other")
    other_id, _ = field_proto.generate_field_id(other.nid)
    check(other_id != signed["field_id"], "two creators cannot produce the same field id")


def test_listing_is_verifiable_without_the_password_key() -> None:
    print("\n-- listing: verifies, hides a password key --")
    account = make_account("creator")
    open_rec, open_key = make_field(account, "Open")
    open_listing = field_proto.listing(open_rec, 3, 7)
    check(field_proto.verify_field(open_listing), "an open listing still verifies")
    check(open_listing["room_key"] == open_key, "an open listing publishes its key")
    check(open_listing["online"] == 3 and open_listing["total"] == 7, "counters survive the listing")

    locked, locked_key = make_field(account, "Locked", "hunter2")
    locked_listing = field_proto.listing(locked, 1, 2)
    check(field_proto.verify_field(locked_listing), "a password listing still verifies")
    check(locked_listing["room_key"] == "", "a password listing never leaks the key")
    check(locked_listing["salt"] == locked["salt"], "the salt travels so the key is derivable")
    check(locked_key not in str(locked_listing), "the derived key is absent from every field")


def test_password_key_derivation() -> None:
    print("\n-- password key: deterministic, field-bound, checked --")
    one = field_proto.generate_field_salt()
    two = field_proto.generate_field_salt()
    a = field_proto.derive_field_key("pw", one, "field-a")
    b = field_proto.derive_field_key("pw", one, "field-a")
    c = field_proto.derive_field_key("pw", two, "field-a")
    d = field_proto.derive_field_key("pw", one, "field-b")
    check(a == b and len(a) == 64, "the same password, salt and field give the same key")
    check(a != c, "a different salt gives a different key")
    check(a != d, "the same password in another field gives a different key")
    check(field_proto.field_key_check(a) == field_proto.field_key_check(b), "the key check matches")
    check(field_proto.field_key_check(a) != field_proto.field_key_check(c), "a wrong key fails the check")


def test_sealed_room_content_roundtrip() -> None:
    print("\n-- room content: sealed with the field's key --")
    account = make_account("creator")
    record, key = make_field(account, "Secret", "pw")
    payload = {
        "server_id": record["field_id"],
        "sender_nid": account.nid,
        "sender": account.name,
        "id": "m1",
        "ts": 2.0,
        "kind": "text",
        "body": "hello field",
    }
    sealed = srv_proto.seal_room_payload(
        key, "msg", payload,
        server_id=record["field_id"], sender=account.nid, msg_id="m1", ts=2.0,
    )
    check(bool(sealed), "a content payload is sealed")
    opened = srv_proto.open_room_payload(key, "msg", sealed)
    check(opened == payload, "the caretaker's key opens it", str(opened))

    wrong = field_proto.derive_field_key("nope", record["salt"], record["field_id"])
    check(srv_proto.open_room_payload(wrong, "msg", sealed) is None, "a wrong password cannot open it")

    forged = dict(sealed, sender="someone-else")
    check(srv_proto.open_room_payload(key, "msg", forged) is None, "the sender is authenticated")


def test_election() -> None:
    print("\n-- election: the creator hosts, the lowest online nID is caretaker --")
    check(field_proto.elect([]) == "", "an empty roster elects nobody")
    check(field_proto.elect(["c", "a", "b"]) == "a", "the lowest nID wins")
    check(field_proto.elect(["zz", "aa"]) == "aa", "the rule is deterministic")
    check(field_proto.elect(["c", "a", "b"], "b") == "b",
          "an online creator hosts even with a higher nID")
    check(field_proto.elect(["c", "a"], "zz") == "a",
          "an absent creator leaves the lowest nID as caretaker")
    check(field_proto.elect([], "zz") == "", "nobody online elects nobody")


# ── the node: announce, list, leave, fail over ──────────────────────────────
def _endpoint(node: FinetNode, port: int) -> None:
    node._field_endpoint = lambda: ("127.0.0.1", port)  # type: ignore[assignment]


def test_node_join_and_snapshot() -> None:
    print("\n-- node: joining publishes a heartbeat and a head record --")
    account = make_account("host")
    node = FinetNode(account, port=0, identity_secret=b"field-test-material")
    _endpoint(node, 19410)
    record, key = make_field(account, "Town Square")

    check(node.join_field(record, key), "a valid record is joined")
    check(record["field_id"] in node.joined_fields, "the field is remembered")
    member = node.dht.get(field_proto.field_member_key(record["field_id"], account.nid))
    check(bool(member) and field_proto.verify_member_record(member), "a signed heartbeat is published")
    head = node.dht.get(field_proto.field_key(record["field_id"]))
    check(bool(head) and field_proto.verify_field(head), "a signed head record is published")

    snapshot = node.field_snapshot()
    row = next((r for r in snapshot if r["field_id"] == record["field_id"]), {})
    check(bool(row), "the field appears in the listing")
    check(row.get("joined") is True and row.get("role") == "creator",
          "the creator who is online is listed as the creator", str(row))
    check(row.get("online") == 1 and row.get("total") == 1, "counters count this member")
    check(str((row.get("caretaker") or {}).get("host")) == "127.0.0.1", "the endpoint comes from the heartbeat")

    roles = node.field_roles()
    check(roles.get(record["field_id"], {}).get("role") == "creator", "the role map agrees")

    check(not node.join_field(dict(record, name="forged"), key), "a tampered record is refused")
    bad = dict(record)
    bad["creator"] = dict(record["creator"], sign_pub="not-a-key")
    check(not node.join_field(bad, key), "a foreign signing key is refused")

    # A record can carry any public key, so the id binding alone cannot stop
    # somebody from signing as the creator.  The hello pin is what does.
    attacker_private, attacker_public = tcrypto.signing_keypair(b"attacker")
    forged = dict(record)
    forged["creator"] = dict(record["creator"], sign_pub=attacker_public)
    forged = field_proto.sign_field(attacker_private, forged)
    check(field_proto.verify_field(forged), "the forged record is internally consistent")
    node._nid_sign_pins[account.nid] = record["creator"]["sign_pub"]
    check(not node.join_field(forged, key), "a pinned nID refuses a swapped signing key")

    check(node.leave_field(record["field_id"]), "leaving the field succeeds")
    check(not node.dht.get(field_proto.field_member_key(record["field_id"], account.nid)),
          "the heartbeat is removed on leave")
    check(bool(node.dht.get(field_proto.field_key(record["field_id"]))),
          "the head record survives: the field outlives its members")


def _share(one: FinetNode, other: FinetNode, record: dict) -> None:
    fid = record["field_id"]
    for source, target in ((one, other), (other, one)):
        member = source.dht.get(field_proto.field_member_key(fid, source.account.nid))
        if member:
            target.dht.put(field_proto.field_member_key(fid, source.account.nid), member)
        head = source.dht.get(field_proto.field_key(fid))
        if head:
            target.dht.put(field_proto.field_key(fid), head)


def test_failover_election() -> None:
    print("\n-- failover: the creator hosts, a caretaker looks after it while they are away --")
    a = FinetNode(make_account("alpha"), port=0, identity_secret=b"field-test-material")
    b = FinetNode(make_account("beta"), port=0, identity_secret=b"field-test-material")
    record, key = make_field(a.account, "Failover Field")
    _endpoint(a, 19411)
    _endpoint(b, 19412)
    check(a.join_field(record, key) and b.join_field(record, key), "both members join")
    _share(a, b, record)

    fid = record["field_id"]
    b._refresh_field_head(fid, "127.0.0.1", 19412)
    snapshot = b.field_snapshot()
    row = next((r for r in snapshot if r["field_id"] == fid), {})
    check((row.get("caretaker") or {}).get("nid") == a.account.nid,
          "a member never claims the seat from the elected one")
    check(b.field_roles()[fid]["role"] == "member", "the creator's guest stays a member")
    check(a.field_roles()[fid]["role"] == "creator",
          "the creator hosts whatever the nID order is")

    # The creator goes offline: its heartbeat is gone from both views.
    for node in (a, b):
        node.dht.delete(field_proto.field_member_key(fid, a.account.nid))
    check(b.field_roles()[fid]["role"] == "caretaker", "the survivor looks after the room")
    check(a.field_roles()[fid]["role"] == "member",
          "a creator with no heartbeat does not host a second copy")
    b._refresh_field_head(fid, "127.0.0.1", 19412)
    head = b.dht.get(field_proto.field_key(fid)) or {}
    claim = head.get("caretaker") or {}
    check(claim.get("nid") == b.account.nid and field_proto.verify_claim(claim),
          "the caretaker signs a fresh claim", str(claim))
    check(head.get("members_online") == 1 and head.get("members_total") == 2,
          "the head record counts one online and two historical members")

    # The creator returns: the room goes back to them and the caretaker follows.
    a._announce_field(fid)
    _share(a, b, record)
    check(a.field_roles()[fid]["role"] == "creator", "the creator hosts again")
    check(b.field_roles()[fid]["role"] == "member", "the caretaker hands the room back")


# ── the server service: persistence and role switching ──────────────────────
def test_server_service_persists_and_restores() -> None:
    print("\n-- server service: a field survives a restart --")
    account = make_account("member")
    net = FakeNetwork()
    svc = ServerService(account, net.submit, current_port=lambda: 19413)
    record, key = make_field(account, "Saved Field")
    server = svc.join_field(record, key)

    check(server["field"]["record"]["field_id"] == record["field_id"], "the signed record is kept")
    saved = ops(net, "save_server")
    check(bool(saved), "joining persists the room")
    row = saved[-1]["server"]
    check(row["field"]["record"]["field_id"] == record["field_id"], "the record is written to disk")

    net2 = FakeNetwork()
    svc2 = ServerService(account, net2.submit, current_port=lambda: 19413)
    restored = svc2.restore_server(dict(row, is_host=True))
    check(restored is not None and restored["is_host"] is False,
          "a restart does not restore straight into 'host'")
    check(bool(ops(net2, "field_join")), "the restored member rejoins the field registry")
    check(bool(ops(net2, "unhost_server")), "a stale host registration is dropped")

    fid = record["field_id"]
    svc2.set_field_role(fid, {"role": "caretaker", "caretaker_nid": account.nid})
    check(svc2.active[fid]["is_host"] is True, "the elected caretaker hosts the room")
    check(bool(ops(net2, "host_server")), "the node registers the room")
    check(bool(ops(net2, "server_room_key")), "the caretaker hands over the content key")

    svc2.set_field_role(
        fid,
        {"role": "member", "caretaker_peer": "peer-x", "caretaker_nid": "n", "host": "10.0.0.5", "port": 19414},
    )
    check(svc2.active[fid]["is_host"] is False, "a demoted caretaker stops hosting")
    check(bool(ops(net2, "unhost_server")), "the node stops relaying")
    check(svc2.active[fid]["host_peer"] == "peer-x", "the room follows the new caretaker")
    check(bool(ops(net2, "send_peer")), "the member re-sends its join to the new caretaker")


def test_field_service_create_join_leave() -> None:
    print("\n-- field service: create, password gate, leave --")
    account = make_account("owner")
    net = FakeNetwork()
    svc = ServerService(account, net.submit, current_port=lambda: 19415)
    fs = FieldService(
        account, net, svc, private_material=b"field-test-material",
        time_source=AdvancingClock(),
    )
    check(fs.can_create, "an unlocked account can create a field")

    server = fs.create_field("My Field", "", "")
    record = fs.record_for(server["id"])
    check(field_proto.verify_field(record), "the created record is signed")
    check(fs.open_key(record, "") == server["room_key"], "an open field is readable by anybody")
    check(bool(ops(net, "field_join")), "creation rejoins the field registry")

    try:
        fs.create_field("   ", "", "")
        check(False, "an empty name is rejected")
    except ValueError as exc:
        check(str(exc) == "empty-name", "an empty name raises empty-name")

    locked = fs.create_field("Locked Field", "", "hunter2")
    locked_record = fs.record_for(locked["id"])
    check(locked_record["protected"] is True, "a password field is marked protected")
    check(locked_record["room_key"] == "", "the derived key is not published")
    check(fs.open_key(locked_record, "hunter2") == locked["room_key"], "the password derives the right key")
    check(fs.open_key(locked_record, "wrong") == "", "a wrong password derives nothing")
    try:
        fs.join_field(locked_record, "wrong")
        check(False, "joining with a wrong password fails")
    except ValueError as exc:
        check(str(exc) == "field-bad-password", "a wrong password raises field-bad-password")

    listing = field_proto.listing(locked_record, 1, 1)
    # A second device joins from the listing alone.
    net2 = FakeNetwork()
    svc2 = ServerService(account, net2.submit, current_port=lambda: 19415)
    fs2 = FieldService(
        account, net2, svc2, private_material=b"field-test-material",
        time_source=AdvancingClock(),
    )
    joined = fs2.join_field(listing, "hunter2")
    check(joined["room_key"] == locked["room_key"], "a listing is enough to join with the password")

    fs.leave_field(server["id"])
    check(server["id"] not in svc.active, "leaving removes the local room")
    check(bool(ops(net, "field_leave")), "the node stops keeping the field alive")
    check(any(c.get("op") == "delete_server" and c.get("server_id") == server["id"] for c in net.submitted),
          "the local transcript is deleted")


# ── the UI ──────────────────────────────────────────────────────────────────
def test_avatar_encoding_and_picker() -> None:
    print("\n-- ui: avatar encoding keeps the QBuffer backing array alive --")
    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory(prefix="field-avatar-", dir=os.environ["FINET_DATA_DIR"]) as folder:
        path = os.path.join(folder, "avatar.png")
        image = QImage(320, 160, QImage.Format.Format_RGB32)
        image.fill(QColor("#d04020"))
        check(image.save(path, "PNG"), "a real non-square image fixture is written")
        encoded = _encode_square(path)
        check(bool(encoded) and len(encoded) <= field_proto.MAX_AVATAR_CHARS,
              "a real image encodes within the avatar limit")
        raw = base64.b64decode(encoded, validate=True)
        decoded = QImage.fromData(raw)
        check(raw.startswith(b"\xff\xd8") and not decoded.isNull(),
              "the avatar is valid base64 containing a JPEG")
        check(decoded.width() == STORE_PX and decoded.height() == STORE_PX,
              "the non-square image becomes a bounded square")
        check(decoded.pixelColor(STORE_PX // 2, STORE_PX // 2).red() > 180,
              "image pixels survive encoding and decoding")
        with patch.object(field_proto, "MAX_AVATAR_CHARS", 1):
            check(_encode_square(path) == "", "the lower-quality retry still enforces the size cap")

        empty = os.path.join(folder, "empty.png")
        invalid = os.path.join(folder, "invalid.png")
        for filename, data in ((empty, b""), (invalid, b"not an image")):
            with open(filename, "wb") as stream:
                stream.write(data)
        for label, filename in (
            ("empty path", ""), ("missing file", os.path.join(folder, "missing.png")),
            ("empty file", empty), ("invalid file", invalid),
        ):
            check(_encode_square(filename) == "", f"the encoder rejects an {label}")

        view = FieldsView(
            None, FakeNetwork(), types.SimpleNamespace(refresh=lambda **_kw: None), None,
        )
        check(view._avatar_b64 == "" and view.btn_avatar.icon().isNull(),
              "the avatar picker starts without an image")
        try:
            with patch.object(QFileDialog, "getOpenFileName", return_value=(path, "")), \
                    patch.object(QMessageBox, "warning") as warning, \
                    patch.object(sys, "excepthook") as slot_errors:
                view.btn_avatar.click()
                check(not slot_errors.called, "the avatar picker slot does not raise", str(slot_errors.call_args))
                check(view._avatar_b64 == encoded, "the avatar button stores the real encoded image")
                check(not view.btn_avatar.icon().isNull(), "the avatar picker updates its preview icon")
                check(not warning.called, "a valid avatar does not show an error")
            icon_key = view.btn_avatar.icon().cacheKey()
            with patch.object(QFileDialog, "getOpenFileName", return_value=("", "")), \
                    patch.object(QMessageBox, "warning") as warning:
                view.btn_avatar.click()
                check(view._avatar_b64 == encoded and view.btn_avatar.icon().cacheKey() == icon_key
                      and not warning.called, "cancelling the picker preserves the previous avatar")
            for label, filename in (("empty", empty), ("invalid", invalid)):
                with patch.object(QFileDialog, "getOpenFileName", return_value=(filename, "")), \
                        patch.object(QMessageBox, "warning") as warning:
                    view.btn_avatar.click()
                    check(warning.call_count == 1, f"the picker warns about an {label} file")
                    check(view._avatar_b64 == encoded and view.btn_avatar.icon().cacheKey() == icon_key,
                          f"an {label} file leaves the previous avatar intact")
            opened = []
            service = types.SimpleNamespace(
                can_create=True, create_field=lambda *_args: {"id": "created-field"},
                refresh=lambda **_kwargs: None,
            )
            with patch.object(view, "svc", service), \
                    patch.object(view, "servers_view", types.SimpleNamespace(open_room=opened.append)), \
                    patch.object(sys, "excepthook") as slot_errors:
                view.name_edit.setText("New field")
                view.btn_create.click()
                check(not slot_errors.called and opened == ["created-field"],
                      "creating a field with an avatar opens the room without a slot error")
                check(view.btn_avatar.icon().isNull() and view._avatar_b64 == "",
                      "creating a field clears its preview with an empty icon")
        finally:
            view.close()
            view.deleteLater()
            app.processEvents()


def test_ui_list_and_separation() -> None:
    print("\n-- ui: the tab renders a field and Fi.Servers ignores it --")
    app = QApplication.instance() or QApplication([])
    account = make_account("viewer")
    net = FakeNetwork()
    svc = ServerService(account, net.submit, current_port=lambda: 19416)
    fs = FieldService(
        account, net, svc, private_material=b"field-test-material",
        time_source=AdvancingClock(),
    )

    pixmap = field_pixmap("", "Field", 48)
    check(pixmap.width() == 48 and pixmap.height() == 48, "the placeholder avatar is square")

    view = FieldsView(account, net, fs, types.SimpleNamespace(open_room=lambda _sid: None))
    row = {
        "field_id": "abc123",
        "name": "Aurora",
        "avatar": "",
        "creator": {"nid": "n1", "name": "Alice"},
        "protected": False,
        "network": ["dht"],
        "online": 4,
        "total": 9,
        "joined": False,
        "role": "",
    }
    view.on_fields([row])
    check(view.list.count() == 1, "one listing is rendered")
    labels = [w.text() for w in view.list.itemWidget(view.list.item(0)).findChildren(QLabel)]
    check(any("Aurora" in text for text in labels), "the name is shown", str(labels))
    check(any("Alice" in text for text in labels), "the owner is shown below the name", str(labels))
    check(any("4" in text for text in labels) and any("9" in text for text in labels),
          "both counters are shown", str(labels))

    record, key = make_field(account, "Joined Field")
    svc.join_field(record, key)
    merged = view._merged_rows()
    offline = next((r for r in merged if r["field_id"] == record["field_id"]), {})
    check(offline.get("joined") is True and offline.get("offline") is True,
          "a joined field stays listed before gossip returns", str(offline))

    i18n.set_lang("EN")
    view.retranslate()
    i18n.set_lang("RU")
    view.retranslate()
    check(True, "retranslate works in both languages")

    svc.active["plain"] = {"id": "plain", "name": "Plain Server", "is_host": False}
    servers = ServersView(account, net, svc, board_service=None)
    servers._refresh_list()
    check(servers.servers.count() == 1, "Fi.Servers lists only the plain room", str(servers.servers.count()))
    check(servers.servers.item(0).data(Qt.ItemDataRole.UserRole) == "plain", "the field is absent from the server list")
    servers._pub_timer.stop()
    servers.close()
    view.close()
    app.processEvents()


def test_field_rooms_are_not_kicked() -> None:
    print("\n-- rooms: losing a caretaker is failover, not eviction --")

    class FakeWindow:
        def __init__(self):
            self.gone = 0
            self.closed = 0

        def host_gone_now(self):
            self.gone += 1

        def close(self):
            self.closed += 1

        def deleteLater(self):
            pass

    stub = types.SimpleNamespace()
    stub.svc = types.SimpleNamespace(active={
        "field": {"id": "field", "host_peer": "P1", "field": {"record": {}}},
        "plain": {"id": "plain", "host_peer": "P1"},
    })
    stub._windows = {"plain": FakeWindow(), "field": FakeWindow()}
    stub._unread = {}
    stub._drafts = {}
    stub._refresh_list = lambda: None
    stub._kick_room = types.MethodType(ServersView._kick_room, stub)
    on_peer_lost = types.MethodType(ServersView.on_peer_lost, stub)
    on_peer_lost("P1")
    check(stub._windows["plain"].gone == 1, "a plain room whose host died is told so")
    check(stub._windows["field"].gone == 0, "a field room is not told the host is gone")
    check("field" in stub.svc.active, "the field stays joined for the election")

    stub._kick_room("field")
    check("field" not in stub._windows, "the field window closes")
    check("field" in stub.svc.active, "the field room itself survives the window")

    stub.svc.active.pop("field")
    stub._kick_room("plain")
    check("plain" not in stub.svc.active, "a plain room is still forgotten when kicked")

    # A field window that has exhausted its rejoin attempts asks for a fresh
    # election instead of declaring the host gone.
    win = types.SimpleNamespace(
        server_data={"id": "field", "field": {"record": {}}},
        _host_gone=False,
        _rejoin_attempts=5,
        _reconnect_notice_shown=True,
        _last_room_event=0.0,
        HOST_GONE_AFTER_ATTEMPTS=6,
        svc=types.SimpleNamespace(rejoin=lambda _sid: False),
        network=FakeNetwork(),
        chat=types.SimpleNamespace(append=lambda _html: None),
    )
    win.host_gone_now = lambda: setattr(win, "_host_gone", True)
    check_conn = types.MethodType(ServerWindow._check_connection, win)
    check_conn()
    check(win._rejoin_attempts == 0, "the counter resets for another round")
    check(bool(ops(win.network, "refresh_fields")), "a fresh election is requested")
    check(win._host_gone is False, "the field window is not declared dead")


def test_ui_identity_and_cooldown() -> None:
    print("\n-- ui: Fields reads as a public square, with a live cooldown meter --")
    app = QApplication.instance() or QApplication([])
    account = make_account("steward")
    net = FakeNetwork()
    svc = ServerService(account, net.submit, current_port=lambda: 19417)
    now = [1_700_000_000.0]
    fs = FieldService(
        account, net, svc, private_material=b"field-test-material",
        time_source=lambda: now[0],
    )
    view = FieldsView(account, net, fs, types.SimpleNamespace(open_room=lambda _sid: None))

    check(not hasattr(view, "lbl_banner_title") and not hasattr(view, "lbl_hint"),
          "the banner plate is gone: the directory speaks for itself")
    check("qlineargradient" not in view.styleSheet(),
          "the Fields directory is flat charcoal, no gradients")

    row = {
        "field_id": "square1", "name": "Town Square", "avatar": "",
        "creator": {"nid": "n1", "name": "Alice"}, "protected": True,
        "network": ["dht"], "online": 2, "total": 5, "joined": True, "role": "caretaker",
    }
    view.on_fields([row])
    labels = [w.text() for w in view.list.itemWidget(view.list.item(0)).findChildren(QLabel)]
    check(any("Alice" in text for text in labels), "the creator is still credited", str(labels))
    check(not any("Владелец" in text or "Owner" in text for text in labels),
          "the creator is never labelled an owner", str(labels))
    check(any(text == i18n.T("fields_caretaker_you") for text in labels),
          "a caretaker row shows the rotating-steward chip", str(labels))
    check(any(text == i18n.T("fields_locked") for text in labels),
          "a password field shows its lock chip", str(labels))

    mine = dict(row, field_id="mine1", name="My Square",
                creator={"nid": account.nid, "name": account.name}, role="creator")
    view.on_fields([row, mine])
    own = [w.text() for w in view.list.itemWidget(view.list.item(0)).findChildren(QLabel)]
    check(any(text == i18n.T("fields_creator_you") for text in own),
          "a Field you created reads as creator, not caretaker", str(own))
    check(not any(text == i18n.T("fields_caretaker_you") for text in own),
          "the creator is never labelled the caretaker", str(own))
    steward = [w.text() for w in view.list.itemWidget(view.list.item(1)).findChildren(QLabel)]
    check(any(text == i18n.T("fields_caretaker_you") for text in steward),
          " somebody else's Field you look after still reads as caretaker", str(steward))
    check(view._poll_timer.interval() == 2000, "the directory re-polls the roles every two seconds")

    # The meter reflects the service: a fresh creation blocks Create and counts
    # down, an expired window frees it, and a missing network clock falls back
    # to the local one instead of blocking creation.
    account.field_created_ts = now[0]
    view._query_cooldown()
    check(not view.btn_create.isEnabled(), "Create is disabled while cooling down")
    check(view.cooldown_bar.value() > 0, "the meter shows the remaining window",
          str(view.cooldown_bar.value()))
    check("{" not in view.cooldown_label.text() and view.cooldown_label.text(),
          "the countdown caption is rendered", view.cooldown_label.text())

    now[0] += 5 * 60 * 60
    view._query_cooldown()
    check(view.btn_create.isEnabled(), "Create is freed once the window expires")
    check(view.cooldown_label.text() == i18n.T("fields_cooldown_ready"),
          "the ready caption is shown", view.cooldown_label.text())

    account.field_created_ts = now[0]
    fs._time_source = lambda: None
    view._query_cooldown()
    check(view.cooldown_label.text() == i18n.T("fields_cooldown_ready"),
          "an offline clock falls back to local time, not an error", view.cooldown_label.text())
    check(view.btn_create.isEnabled(), "an offline meter still frees Create")

    view._cd_timer.stop()
    view.close()
    view.deleteLater()
    app.processEvents()


class _RecordingPeer(PeerConnection):
    """A real peer connection that keeps what the host asked it to send.

    Subclassing matters: ``encrypted`` is a property on the class, so a
    duck-typed stand-in would let an attribute nobody sets back in.
    """

    def __init__(self, peer_id: str, profile: dict) -> None:
        super().__init__(peer_id, None, None, profile)
        self.sent: list = []
        self.enc_send_key = self.enc_recv_key = b"\x07" * 32

    async def send(self, packet):
        self.sent.append(packet)
        return True


class _StubBoards:
    def handle_server_board(self, _payload):
        return None


def test_channels_belong_to_the_creator() -> None:
    print("\n-- channels: a Field is a list of chats and voice channels its creator shapes --")
    defaults = srv_proto.default_channels()
    check([c["kind"] for c in defaults] == ["text", "voice"],
          "a Field starts with one chat and one voice channel")
    check(all(c["name"] == "" for c in defaults),
          "the default names stay empty so every reader translates them")
    check(srv_proto.channels_of({}) == defaults, "a config without a list falls back to the defaults")
    check(srv_proto.make_channel("   ", "text") is None, "an empty name is refused")
    check(srv_proto.make_channel("Lobby", "stage") is None, "an unknown kind is refused")
    made = srv_proto.make_channel("  Lobby  ", "voice")
    check(bool(made) and made["name"] == "Lobby" and made["kind"] == "voice",
          "a creator's name is trimmed and kept verbatim")
    cleaned = srv_proto.channels_of({"channels": [made, dict(made), "junk", {"id": "y", "kind": "nope"}]})
    check(len([c for c in cleaned if c["id"] == made["id"]]) == 1, "a duplicate id is dropped")
    check(any(c["kind"] == "text" for c in cleaned), "a chat is always available")
    capped = srv_proto.channels_of({"channels": [
        {"id": f"c{i}", "kind": "text", "name": f"room {i}"} for i in range(srv_proto.CHANNEL_LIMIT + 5)
    ]})
    check(len(capped) == srv_proto.CHANNEL_LIMIT, "the list is capped", str(len(capped)))

    # The creator hosts: the edit is applied and broadcast from here.
    account = make_account("shaper")
    net = FakeNetwork()
    svc = ServerService(account, net.submit, current_port=lambda: 19418)
    record, key = make_field(account, "Shaped Field")
    server = svc.join_field(record, key)
    server["is_host"] = True
    before = len(srv_proto.channels_of(server["config"]))
    added = svc.add_channel("news", "text")
    check(bool(added), "the creator adds a chat while hosting")
    check(len(srv_proto.channels_of(server["config"])) == before + 1, "the list grew by one")
    check(any(c["name"] == "news" for c in server["config"]["channels"]), "the new chat is in the config")
    check(any(c["id"] == added["id"] for c in server["config"]["channels"]),
          "the id handed back is the id stored, so the caller can open that chat")
    check(bool(ops(net, "relay_server")), "the new list is broadcast to the room")
    check(any(p.get("action") == "admin" for p in
              [cmd["packet"] for cmd in ops(net, "relay_server")]),
          "the broadcast carries the config, so a caretaker handover keeps the list")

    # A caretaker looks after the room but cannot shape it.
    steward = make_account("steward")
    net2 = FakeNetwork()
    svc2 = ServerService(steward, net2.submit, current_port=lambda: 19419)
    rec2, key2 = make_field(account, "Stewarded Field")
    srv2 = svc2.join_field(rec2, key2)
    srv2["is_host"] = True
    check(svc2.add_channel("hack", "text") is None, "a caretaker cannot add a channel")
    check(not any(c["name"] == "hack" for c in srv2["config"].get("channels") or []),
          "the caretaker's config is untouched")

    # The creator on a machine that is not hosting: the request travels to the
    # caretaker, which checks the creator's nID again before applying it.
    server["is_host"] = False
    server["host_peer"] = "CARETAKER"
    svc.add_channel("ask", "voice")
    check(not any(c["name"] == "ask" for c in server["config"]["channels"]),
          "nothing is applied locally before the host answers")
    sent = ops(net, "send_peer")
    check(bool(sent) and sent[-1]["peer_id"] == "CARETAKER"
          and sent[-1]["packet"]["action"] == "channel",
          "the request goes to the machine hosting the room", str(sent[-1:]))

    # The host is the authority: it checks the creator's nID, not a claimed flag.
    node = FinetNode(account, port=0, identity_secret=b"field-test-material")
    fid = record["field_id"]
    node.hosted_servers[fid] = server
    creator_peer = _RecordingPeer("creator-peer", {"nid": account.nid, "name": account.name})
    guest_peer = _RecordingPeer("guest-peer", {"nid": "somebody-else", "name": "Guest"})
    for peer in (creator_peer, guest_peer):
        node.peers[peer.peer_id] = peer
        node.server_members.setdefault(fid, set()).add(peer.peer_id)
    request = {"action": "channel", "protocol": PROTOCOL_SERVER,
               "payload": {"server_id": fid, "op": "add", "name": "intruder", "kind": "text"}}
    asyncio.run(node._handle_server(guest_peer, request))
    check(not any(c["name"] == "intruder" for c in server["config"]["channels"]),
          "the host refuses a channel from anybody but the creator")
    check(not guest_peer.sent, "a refused request is not relayed to the room")
    request["payload"]["name"] = "announcements"
    asyncio.run(node._handle_server(creator_peer, request))
    check(any(c["name"] == "announcements" for c in server["config"]["channels"]),
          "the host accepts the creator's channel")
    check(any(p.get("action") == "admin" for p in guest_peer.sent),
          "the room learns the new list from the host")
    check("channel" in srv_proto.ROOM_ENCRYPTED_ACTIONS,
          "a channel request is sealed like the rest of the room content")


def test_channel_edits_are_discord_like() -> None:
    print(chr(10) + "-- channels: rename, delete and reorder, and who may do it --")
    cfg = {"channels": srv_proto.default_channels()}
    changed, notice = srv_proto.apply_channel_op(cfg, "add", name="news", kind="text")
    check(changed and notice and notice["key"] == "notice_channel_added",
          "adding reports the channel notice")
    news = srv_proto.channel_by_id(cfg, [c["id"] for c in cfg["channels"] if c["name"] == "news"][0])
    check(bool(news), "the new channel can be found by id")

    changed, notice = srv_proto.apply_channel_op(cfg, "rename", chan=news["id"], name="  updates  ")
    check(changed and notice["key"] == "notice_channel_renamed",
          "renaming reports the rename notice", str(notice))
    renamed = srv_proto.channel_by_id(cfg, news["id"]) or {}
    check(renamed.get("name") == "updates", "the new name is trimmed and stored", str(renamed))
    check(notice["args"]["old"] == "news" and notice["args"]["name"] == "updates",
          "the notice names both sides of the rename", str(notice["args"]))
    changed, _ = srv_proto.apply_channel_op(cfg, "rename", chan=news["id"], name="   ")
    check(not changed and (srv_proto.channel_by_id(cfg, news["id"]) or {}).get("name") == "updates",
          "an empty name is refused")
    changed, _ = srv_proto.apply_channel_op(cfg, "rename", chan=news["id"], name="updates")
    check(not changed, "renaming to the same name changes nothing")

    changed, _ = srv_proto.apply_channel_op(cfg, "rename", chan="nope", name="x")
    check(not changed, "an unknown channel id is refused")
    changed, _ = srv_proto.apply_channel_op(cfg, "delete", chan="general")
    check(not changed and srv_proto.channel_by_id(cfg, "general"),
          "the built-in chat cannot be deleted")
    changed, _ = srv_proto.apply_channel_op(cfg, "delete", chan="voice")
    check(not changed, "nor the built-in voice channel")

    # Ordering stays inside a kind: chats do not jump over voice channels.
    srv_proto.apply_channel_op(cfg, "add", name="second", kind="text")
    ids = [c["id"] for c in cfg["channels"] if c["kind"] == "text"]
    changed, _ = srv_proto.apply_channel_op(cfg, "move", chan=ids[-1], index=0)
    check(changed and [c["id"] for c in cfg["channels"] if c["kind"] == "text"][0] == ids[-1],
          "a chat moves to the top of the chat list")
    kinds = [c["kind"] for c in cfg["channels"]]
    check(kinds.index("voice") < kinds.index("text", kinds.index("text") + 1)
          or kinds.count("voice") == 1,
          "the move never interleaves chats and voice channels", str(kinds))
    changed, _ = srv_proto.apply_channel_op(cfg, "move", chan=ids[-1], index=0)
    check(not changed, "moving to the position it already holds is a no-op")
    changed, _ = srv_proto.apply_channel_op(cfg, "move", chan=ids[-1], index=99)
    check(changed, "an out-of-range index is clamped instead of refusing")

    changed, notice = srv_proto.apply_channel_op(cfg, "delete", chan=news["id"])
    check(changed and notice["key"] == "notice_channel_deleted",
          "deleting reports the delete notice", str(notice))
    check(srv_proto.channel_by_id(cfg, news["id"]) is None, "the channel is gone")
    check(any(c["kind"] == "text" for c in srv_proto.channels_of(cfg))
          and any(c["kind"] == "voice" for c in srv_proto.channels_of(cfg)),
          "a room always keeps at least one chat and one voice channel")

    # The service: creator hosts, creator edits, caretaker cannot.
    account = make_account("editor")
    net = FakeNetwork()
    svc = ServerService(account, net.submit, current_port=lambda: 19421)
    record, key = make_field(account, "Editable Field")
    server = svc.join_field(record, key)
    server["is_host"] = True
    made = svc.add_channel("lounge", "voice")
    check(svc.rename_channel(made["id"], "Lounge") is True, "the creator renames a channel")
    check(any(c["name"] == "Lounge" for c in server["config"]["channels"]),
          "the rename reached the config")
    check(any(p.get("action") == "admin" for p in
              [cmd["packet"] for cmd in ops(net, "relay_server")]),
          "and is broadcast to the room")
    check(svc.delete_channel(made["id"]) is True, "the creator deletes it again")
    check(not any(c["name"] == "Lounge" for c in server["config"]["channels"]),
          "the channel left the config")
    check(svc.delete_channel("general") is False, "the built-in chat stays")

    steward = make_account("editor-steward")
    net2 = FakeNetwork()
    svc2 = ServerService(steward, net2.submit, current_port=lambda: 19422)
    rec2, key2 = make_field(account, "Stewarded Edit Field")
    srv2 = svc2.join_field(rec2, key2)
    srv2["is_host"] = True
    kept = srv_proto.channels_of(srv2["config"])[0]["id"]
    check(svc2.rename_channel(kept, "hijack") is False, "a caretaker cannot rename")
    check(svc2.delete_channel(kept) is False, "nor delete")
    check(not any(c["name"] == "hijack" for c in srv2["config"].get("channels") or []),
          "the caretaker's config is untouched")

    # A creator who is not hosting sends the edit to the machine that is.
    server["is_host"] = False
    server["host_peer"] = "CARETAKER-2"
    target = srv_proto.channels_of(server["config"])[0]["id"]
    before = len(ops(net, "send_peer"))
    check(svc.rename_channel(target, "renamed-remotely") is True,
          "the creator may ask the host to rename")
    sent = ops(net, "send_peer")
    check(len(sent) == before + 1 and sent[-1]["peer_id"] == "CARETAKER-2"
          and sent[-1]["packet"]["payload"].get("op") == "rename",
          "the rename request goes to the hosting machine", str(sent[-1:]))



def test_room_channel_sidebar() -> None:
    print("\n-- room: chats and voice channels, creator vs caretaker, refreshed every 2 s --")
    app = QApplication.instance() or QApplication([])
    account = make_account("shaper-ui")
    net = FakeNetwork()
    svc = ServerService(account, net.submit, current_port=lambda: 19420)
    record, key = make_field(account, "Sidebar Field")
    server = svc.join_field(record, key)
    server["is_host"] = True
    window = ServerWindow(server, account, net, svc, _StubBoards())
    try:
        check(window._is_field, "the window knows it is a Field")
        check(window.chats.count() == 2 and window.voice_chans.count() == 1,
              "both lists start with their default channels",
              f"{window.chats.count()}/{window.voice_chans.count()}")
        ids = [window.chats.item(i).data(Qt.ItemDataRole.UserRole)
               for i in range(window.chats.count())]
        check(srv_proto.ACTIONS_CHANNEL in ids,
              "the fixed #Actions channel is listed next to the general chat", ids)
        check(not window.btn_add_chat.isHidden() and not window.btn_add_voice.isHidden()
              and not window.btn_ren_chat.isHidden() and not window.btn_del_chat.isHidden()
              and not window.btn_ren_voice.isHidden() and not window.btn_del_voice.isHidden(),
              "the create/rename/delete channel tools are on screen")
        check(window.btn_ren_chat.isEnabled() and window.btn_del_chat.isEnabled()
              and window.btn_ren_voice.isEnabled() and window.btn_del_voice.isEnabled(),
              "the open channels arm their edit buttons")
        check(window._channel == srv_proto.GENERAL_CHANNEL, "the first chat is open")
        check(window._voice_channel == srv_proto.VOICE_CHANNEL, "the first voice channel is selected")
        check(not window.voice_bar.isHidden(),
              "the ГЧ bar is on screen before the user has joined")
        check(not window.btn_voice.isHidden() and window.btn_screen.isHidden(),
              "the bar shows Join Voice, and hides the demonstration until joined")
        check(i18n.T("chan_voice") in window.lbl_voice_chan.text()
              or "ГЧ" in window.lbl_voice_chan.text(),
              "the bar names the selected voice channel", window.lbl_voice_chan.text())
        window._on_voice_joined(True)
        check(not window.btn_screen.isHidden(),
              "the demonstration button appears once voice is joined")
        window._on_voice_joined(False)
        check(window.btn_screen.isHidden(),
              "leaving voice hides the demonstration button again")
        check(i18n.T("fields_creator_you") in window.server_info.text(),
              "the creator is told they are the creator, not the caretaker",
              window.server_info.text())
        check(window._info_timer.interval() == 2000, "the room refreshes every two seconds")
        check(not window.btn_admin.isHidden(),
              "the Field creator can open the admin panel even when a caretaker hosts")

        window._dispatch("hello general", None)
        check("hello general" in window.chat.toPlainText(), "a line lands in the open chat")
        news = svc.add_channel("news", "text")
        window._chan_sig = None
        window._refresh_channels()
        check(window.chats.count() == 3, "the new chat appears in the list")
        check([window.chats.item(i).text() for i in range(window.chats.count())][-1] == "news",
              "a creator-named channel keeps its name")

        window._switch_chat(news["id"])
        check("hello general" not in window.chat.toPlainText(),
              "another channel's transcript is not on screen")
        window._dispatch("hello news", None)
        check("hello news" in window.chat.toPlainText(), "the new chat has its own transcript")
        window._switch_chat(srv_proto.GENERAL_CHANNEL)
        text = window.chat.toPlainText()
        check("hello general" in text and "hello news" not in text,
              "switching back redraws only this channel's lines", text)

        # A line for another chat arrives while this one is open.  Remembering it
        # as "already drawn" would hide it from its own chat for good.
        window.on_packet("host", {"action": "msg", "protocol": PROTOCOL_SERVER,
                                  "payload": {"server_id": server["id"], "id": "late-line",
                                              "kind": "text", "body": "late news",
                                              "sender": "Guest", "sender_nid": "n-guest",
                                              "chan": news["id"]}})
        check("late news" not in window.chat.toPlainText(), "another chat's line is not drawn here")
        check("late-line" not in window._rendered_msg_ids,
              "a skipped line is not remembered as rendered")
        window._switch_chat(news["id"])
        check("hello news" in window.chat.toPlainText() and "late news" in window.chat.toPlainText(),
              "a channel keeps its own lines, even ones that arrived while it was closed")
        window._switch_chat(srv_proto.GENERAL_CHANNEL)

        # The caretaker's config arrives as an admin push and reshapes the list.
        pushed = srv_proto.channels_of(server["config"]) + [srv_proto.make_channel("from-caretaker", "voice")]
        window.on_packet("host", {"action": "admin", "protocol": PROTOCOL_SERVER,
                                  "payload": {"server_id": server["id"],
                                              "config": {"channels": pushed}, "notices": []}})
        check(window.voice_chans.count() == 2, "a voice channel added elsewhere appears here")
        check(window._voice_channel in [c["id"] for c in pushed if c["kind"] == "voice"],
              "a voice channel stays selected")

        window._on_info_tick()
        check(bool(ops(net, "refresh_fields")), "the tick asks for a fresh election")
        check(not ops(net, "refresh_fields")[-1].get("force"),
              "the two-second tick recomputes locally instead of flooding the mesh")
        window.retranslate()
        check(window.chats.count() == 3 and window.voice_chans.count() == 2,
              "a language switch keeps the lists")
    finally:
        window._info_timer.stop()
        window._conn_timer.stop()
        window.close()
        window.deleteLater()
        app.processEvents()

    # The same Field seen by somebody else: no shaping buttons, and the line
    # names whoever is looking after the room.
    guest = make_account("guest-ui")
    net2 = FakeNetwork()
    svc2 = ServerService(guest, net2.submit, current_port=lambda: 19421)
    srv2 = svc2.join_field(record, key)
    srv2["host_peer"] = "CARETAKER"
    srv2["members"] = {"CARETAKER": {"nid": "n-care", "name": "Steward", "snpid": "s-care"}}
    win2 = ServerWindow(srv2, guest, net2, svc2, _StubBoards())
    try:
        check(not win2.btn_add_chat.isHidden() and not win2.btn_add_voice.isHidden(),
              "the tools are visible for a guest too — the service is the gate")
        check(i18n.T("fields_creator_you") not in win2.server_info.text(),
              "a guest is never labelled the creator")
        check("Steward" in win2.server_info.text(),
              "the caretaker looking after the room is named", win2.server_info.text())
        srv2["is_host"] = True
        win2._refresh_server_info()
        check(i18n.T("fields_caretaker_you") in win2.server_info.text(),
              "the guest who took over reads as the caretaker", win2.server_info.text())
        with patch.object(QMessageBox, "warning") as warned:
            win2._add_channel("text")
        check(warned.called, "the creator-only gate answers a guest who tries anyway")
    finally:
        win2._info_timer.stop()
        win2._conn_timer.stop()
        win2.close()
        win2.deleteLater()
        app.processEvents()

    # A plain Fi.Server stays one room: no channel sidebar at all.
    plain = svc.create_server("Plain Room")
    win3 = ServerWindow(plain, account, net, svc, _StubBoards())
    try:
        check(not win3._is_field and not hasattr(win3, "chats"),
              "Fi.Servers keeps its single room, so Fields stays distinct")
        check(win3.btn_voice.parent() is not win3.voice_bar
              and win3.btn_screen.parent() is not win3.voice_bar,
              "the hidden voice bar no longer steals the room header buttons")
        check(not win3.btn_voice.isHidden() and not win3.btn_screen.isHidden(),
              "voice and screen sharing stay visible in a plain room header")
        svc.current_id = ""
        check(win3._select_room() == plain["id"] and svc.current_id == plain["id"],
              "an action selects its own room before touching the service")
    finally:
        win3._info_timer.stop()
        win3._conn_timer.stop()
        win3.close()
        win3.deleteLater()
        app.processEvents()


def main() -> int:
    test_record_signature_and_id_binding()
    test_listing_is_verifiable_without_the_password_key()
    test_password_key_derivation()
    test_sealed_room_content_roundtrip()
    test_election()
    test_node_join_and_snapshot()
    test_failover_election()
    test_server_service_persists_and_restores()
    test_field_service_create_join_leave()
    test_avatar_encoding_and_picker()
    test_ui_list_and_separation()
    test_ui_identity_and_cooldown()
    test_field_rooms_are_not_kicked()
    test_channels_belong_to_the_creator()
    test_channel_edits_are_discord_like()
    test_room_channel_sidebar()

    print("\n" + "=" * 60)
    print(f"{total - failed}/{total} checks passed")
    if failed:
        print(f"FAILED: {failed} check(s)")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
