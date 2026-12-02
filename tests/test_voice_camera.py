"""ГЧ: кнопка «Выйти из ГЧ» и камера комнаты.

Two things a user asked for, and the failure modes they would have produced:

* the voice window had no way out — the only exit was closing the dialog, which
  threw the room away with it, so "Подключено" sat there with no follow-up;
* a camera has to be *visible*: to its owner (button state, a status line and a
  self-preview) and to the whole room (a roster flag, a tile label and a chat
  notice).  A camera nobody can see is a camera nobody trusts.

The transport is the room's existing broadcast relay, so the interesting rules
are the ones that separate a camera from a desktop: an "admins demonstrate only"
room must still allow a member's own face, the room's master switch must still
stop both, and one member owns exactly one broadcast slot.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
import types
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import numpy as np  # noqa: E402

from PyQt6.QtCore import Qt  # noqa: E402

from finet.core.account import Account  # noqa: E402
from finet.core.e2ee import public_key_b64  # noqa: E402
from finet.core.identity import (  # noqa: E402
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.services import screen_service as svc  # noqa: E402
from finet.services.server_service import ServerService  # noqa: E402
from finet.ui.i18n import LANG_DICT, T, set_lang  # noqa: E402

checks: List[tuple] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    suffix = f"  ({detail})" if detail else ""
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{suffix}")


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


_APP = None


def qt_app():
    """One shared QApplication — a second one can kill the process silently."""
    global _APP
    from PyQt6.QtWidgets import QApplication

    if _APP is None:
        _APP = QApplication.instance() or QApplication([])
    return _APP


def flush(ms: int) -> None:
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        qt_app().processEvents()
        time.sleep(0.01)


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


def stub_probe(cameras=(0, 2)):
    """Answer the camera probe without touching a driver."""
    from finet.ui import screen_share as ui_screen

    ui_screen.list_camera_indexes = lambda max_tried=4, qt_count=None: list(cameras)
    ui_screen.system_audio_status = lambda: {"available": False}
    return ui_screen


# ── host-side transport ──────────────────────────────────────────────────────
class FakeLoop:
    def call_soon_threadsafe(self, callback, *args) -> None:
        callback(*args)


class FakeConn:
    def __init__(self, peer_id: str, nid: str, name: str, snpid: str) -> None:
        self.peer_id = peer_id
        self.profile = {"nid": nid, "name": name, "snpid": snpid}
        self.sent: List[Dict] = []

    async def send(self, packet: Dict) -> None:
        self.sent.append(packet)

    def payloads(self) -> List[Dict]:
        """What the host answered this peer directly (refusals never relay)."""
        return [pkt.get("payload") or {} for pkt in self.sent]


class FakeNode:
    def __init__(self) -> None:
        self.account = types.SimpleNamespace(nid="HOSTNID", name="Host", snpid="HOSTSNP")
        self.peer_id = "HOSTPEER"
        self.hosted_servers: Dict[str, Dict] = {}
        self.server_members: Dict[str, set] = {}
        self.server_member_profiles: Dict[str, Dict] = {}
        self.peers: Dict[str, Any] = {}
        self.relayed: List[tuple] = []
        self._loop = FakeLoop()

    async def relay_server(self, server_id, pkt, exclude=None) -> None:
        self.relayed.append((server_id, pkt))

    def payloads(self, sub: str) -> List[Dict]:
        out = []
        for _sid, pkt in self.relayed:
            payload = pkt.get("payload") or {}
            if payload.get("sub") == sub:
                out.append(payload)
        return out


def host_with(config: Dict) -> tuple:
    node = FakeNode()
    node.hosted_servers["SRV1"] = {"id": "SRV1", "config": config}
    return node, svc.ScreenRelayHost(node)


def start_share(relay, conn, **extra) -> None:
    run(relay.handle_control(conn, "SRV1", dict(
        {"sub": "screen", "op": svc.OP_START, "nid": conn.profile["nid"],
         "audio": [], "fps": 12}, **extra)))


ADMINS_ONLY = {"screen_share_enabled": True, "screen_share_mode": "admins", "moderators": {"MOD1": {}}}
OPEN = {"screen_share_enabled": True, "screen_share_mode": "all"}
OFF = {"screen_share_enabled": False, "screen_share_mode": "all"}


def test_camera_is_not_a_desktop() -> None:
    print("\n-- правила: камера — не демонстрация экрана --")
    check("камера разрешена даже в комнате «только админы»",
          svc.can_broadcast(ADMINS_ONLY, is_host=False, snpid="OTHER", kind=svc.SHARE_CAMERA))
    check("демонстрация экрана тому же участнику запрещена",
          not svc.can_broadcast(ADMINS_ONLY, is_host=False, snpid="OTHER"))
    check("модератор по-прежнему может показывать экран",
          svc.can_broadcast(ADMINS_ONLY, is_host=False, snpid="MOD1"))
    check("выключенные демонстрации останавливают и камеру",
          not svc.can_broadcast(OFF, is_host=False, kind=svc.SHARE_CAMERA))
    check("выключенные демонстрации останавливают и хоста",
          not svc.can_broadcast(OFF, is_host=True))

    node, relay = host_with(ADMINS_ONLY)
    member = FakeConn("MEMBERPEER", "MEMBERNID", "Member", "OTHERSNP")
    start_share(relay, member, kind=svc.SHARE_CAMERA)
    share = relay.share_for("SRV1", "MEMBERNID")
    check("хост принимает камеру от простого участника", share is not None)
    check("трансляция помечена как камера", getattr(share, "kind", "") == svc.SHARE_CAMERA,
          getattr(share, "kind", ""))
    check("отказа не было",
          not [p for p in node.payloads("screen") if p.get("op") == svc.OP_DENIED])

    node2, relay2 = host_with(ADMINS_ONLY)
    member2 = FakeConn("MEMBERPEER", "MEMBERNID", "Member", "OTHERSNP")
    start_share(relay2, member2)
    check("тот же участник без kind по-прежнему не может показывать экран",
          relay2.share_for("SRV1", "MEMBERNID") is None)
    denials = [p for p in member2.payloads() if p.get("op") == svc.OP_DENIED]
    check("и получает явный отказ", bool(denials), str(denials))
    check("отказ объясняется правами, а не чем-то ещё",
          bool(denials) and denials[0].get("reason") == "admins-only",
          str(denials[0] if denials else {}))
    check("отказ адресован именно ему",
          bool(denials) and denials[0].get("target") == "MEMBERNID",
          str(denials[0] if denials else {}))
    check("и не расходится по остальной комнате", not node2.payloads("screen"))

    _node3, relay3 = host_with(OFF)
    member3 = FakeConn("MEMBERPEER", "MEMBERNID", "Member", "OTHERSNP")
    start_share(relay3, member3, kind=svc.SHARE_CAMERA)
    check("запрет комнаты сильнее кнопки камеры", relay3.share_for("SRV1", "MEMBERNID") is None)
    denied3 = [p for p in member3.payloads() if p.get("op") == svc.OP_DENIED]
    check("камера получает отказ по имени причины",
          bool(denied3) and denied3[0].get("reason") == "disabled", str(denied3))

    _node4, relay4 = host_with(ADMINS_ONLY)
    member4 = FakeConn("MEMBERPEER", "MEMBERNID", "Member", "OTHERSNP")
    start_share(relay4, member4, kind="nonsense")
    got = relay4.share_for("SRV1", "MEMBERNID")
    check("неизвестный вид трансляции не обходит правила, а становится экраном",
          got is None or got.kind == svc.SHARE_SCREEN, getattr(got, "kind", ""))


def test_kind_travels_to_members() -> None:
    print("\n-- roster: участники узнают, что именно транслируется --")
    record = {"nid": "N", "name": "Name", "started": 1.0}
    check("запись без вида трансляции читается как экран",
          svc.describe_share(record)["kind"] == svc.SHARE_SCREEN)
    check("камера доходит до viewer'а",
          svc.describe_share(dict(record, kind=svc.SHARE_CAMERA))["kind"] == svc.SHARE_CAMERA)
    check("вид по умолчанию у HostedShare — экран",
          svc.HostedShare("N", "Name", "", [], 0).kind == svc.SHARE_SCREEN)

    node, relay = host_with(OPEN)
    payload = run(relay.start_local_share(
        "SRV1", node.account.nid, "Host", "HOSTSNP", [], 12, None, [],
        kind=svc.SHARE_CAMERA,
    ))
    check("собственная камера хоста регистрируется камерой",
          payload.get("kind") == svc.SHARE_CAMERA, str(payload))
    states = [p for p in node.payloads("screen") if p.get("op") == svc.OP_STATE]
    check("состояние комнаты содержит вид трансляции",
          bool(states) and states[-1]["shares"][0]["kind"] == svc.SHARE_CAMERA,
          str(states[-1:]))


# ── the voice window itself ──────────────────────────────────────────────────
class _Net:
    _loop = None

    def submit(self, _op) -> None:
        pass


def _dialog(account: Account, **hooks):
    from finet.ui.servers import VoiceDialog

    net = _Net()
    events: List[Dict] = []
    server_data = {"id": "S1", "config": {"voice_enabled": True}, "members": {}}
    dlg = VoiceDialog(
        account, server_data, events.append, net, None, "pw", **hooks,
    )
    dlg.events = events  # type: ignore[attr-defined]
    return dlg


def _join(dlg) -> None:
    """Put the dialog in the state a successful join leaves it in."""
    dlg._joined = True
    dlg.btn_leave.setEnabled(True)
    dlg.btn_camera.setEnabled(True)
    dlg._participants[dlg.account.nid] = {
        "nid": dlg.account.nid, "name": dlg.account.name, "snpid": dlg.account.snpid,
        "speaking": False, "muted": False, "deafened": False, "voice_fx": False,
        "camera": False,
    }
    dlg._refresh_participants()


def _leave_events(dlg) -> List[Dict]:
    return [e for e in dlg.events if e.get("sub") == "leave"]


def _states(dlg) -> List[Dict]:
    return [e for e in dlg.events if e.get("sub") == "state"]


def _own_labels(dlg) -> List[str]:
    return [dlg.participants.item(i).text() for i in range(dlg.participants.count())]


def _pick_camera(dlg, wanted: int) -> None:
    """Select a probed camera in the picker."""
    for row in range(dlg.camera_device.count()):
        if dlg.camera_device.itemData(row) == wanted:
            dlg.camera_device.setCurrentIndex(row)
            return
    raise AssertionError(f"camera {wanted} is not in the picker")


class _Source:
    """A capture source that either has a frame or does not."""

    def __init__(self, frame=None) -> None:
        self._frame = frame

    def latest(self):
        return self._frame

    def close(self) -> None:
        self._frame = None


def _frame(width: int = 32, height: int = 24):
    return np.zeros((height, width, 3), dtype=np.uint8)


def test_leave_button() -> None:
    print("\n-- ГЧ: кнопка «Выйти из ГЧ» --")
    set_lang("RU")
    stub_probe()
    acc = make_account("leave")
    dlg = _dialog(acc)
    dlg.show()
    flush(50)
    check("окно ГЧ открыто", dlg.isHidden() is False)
    check("кнопка выхода есть в самом окне ГЧ", hasattr(dlg, "btn_leave"))
    check("она подписана «Выйти из ГЧ»", dlg.btn_leave.text() == "Выйти из ГЧ", dlg.btn_leave.text())
    check("до входа в ГЧ кнопка неактивна", dlg.btn_leave.isEnabled() is False)
    check("кнопка камеры до входа неактивна", dlg.btn_camera.isEnabled() is False)

    _join(dlg)
    check("после входа кнопка выхода активна", dlg.btn_leave.isEnabled() is True)
    dlg.btn_leave.click()
    check("выход отправляет в комнату leave", len(_leave_events(dlg)) == 1, str(len(_leave_events(dlg))))
    check("голосовое соединение сброшено", dlg._joined is False)
    check("окно при этом не закрылось", dlg.isHidden() is False)
    check("кнопка «Войти» снова доступна", dlg.btn_join.isEnabled() is True)
    check("кнопка выхода снова погашена", dlg.btn_leave.isEnabled() is False)
    check("кнопка камеры тоже погашена", dlg.btn_camera.isEnabled() is False)
    check("участник-владелец убран из списка", dlg.account.nid not in dlg._participants)
    check("статус говорит, что пользователь вышел",
          dlg.status_label.text() == T("voice_left"), dlg.status_label.text())

    dlg._leave_voice()
    check("повторный выход ничего не отправляет", len(_leave_events(dlg)) == 1)

    # The window's own close does the same teardown — one path, not two.
    _join(dlg)
    dlg.close()
    check("закрытие окна тоже отправляет leave", len(_leave_events(dlg)) == 2, str(len(_leave_events(dlg))))
    check("и закрывает окно", dlg.isHidden() is True)


def test_camera_button_and_preview() -> None:
    print("\n-- ГЧ: кнопка камеры и предпросмотр себя --")
    set_lang("RU")
    stub_probe()
    acc = make_account("camera")
    started: List[Any] = []
    stopped: List[int] = []
    source = _Source(_frame())

    dlg = _dialog(
        acc,
        start_camera=lambda index: started.append(index) or {"ok": True, "source": source},
        stop_camera=lambda: stopped.append(1),
    )
    flush(400)
    check("предпросмотр скрыт до включения камеры", dlg.cam_preview.isVisibleTo(dlg) is False)
    check("признак камеры публикуется", "camera" in dlg._state_payload(), str(sorted(dlg._state_payload())))
    check("в состоянии по умолчанию камера выключена",
          dlg._state_payload()["camera"] is False)

    _join(dlg)
    check("после входа камера доступна", dlg.btn_camera.isEnabled() is True)
    _pick_camera(dlg, 2)
    dlg.btn_camera.click()
    check("запрошена выбранная камера", started == [2], str(started))
    check("камера помечена включённой", dlg._camera_on is True)
    check("кнопка сменилась на «выключить»", "выключить" in dlg.btn_camera.text(), dlg.btn_camera.text())
    check("владелец видит у себя подпись «камера включена»",
          "камера" in dlg.cam_status.text().lower(), dlg.cam_status.text())
    check("предпросмотр показан", dlg.cam_preview.isVisibleTo(dlg) is True)
    check("таймер предпросмотра запущен", dlg._preview_timer.isActive() is True)
    states = _states(dlg)
    check("комната получила состояние с camera=True",
          bool(states) and states[-1].get("camera") is True, str(states[-1:]))
    check("владелец видит у себя значок камеры",
          any("камера" in text for text in _own_labels(dlg)), str(_own_labels(dlg)))

    dlg._draw_camera_preview()
    check("предпросмотр рисует кадр", not dlg.cam_preview.pixmap().isNull())

    dlg.btn_camera.click()
    check("камера выключена", dlg._camera_on is False)
    check("хук остановки вызван", stopped == [1], str(stopped))
    check("предпросмотр снова скрыт", dlg.cam_preview.isVisibleTo(dlg) is False)
    check("таймер предпросмотра остановлен", dlg._preview_timer.isActive() is False)
    states = _states(dlg)
    check("комната получила camera=False",
          bool(states) and states[-1].get("camera") is False, str(states[-1:]))

    # A camera whose driver never delivers a frame must give up on its own:
    # the grabber thread reports failure only by staying silent.
    silent: List[Any] = []
    halted: List[int] = []
    dlg2 = _dialog(
        acc,
        start_camera=lambda index: silent.append(index) or {"ok": True, "source": _Source(None)},
        stop_camera=lambda: halted.append(1),
    )
    _join(dlg2)
    dlg2.btn_camera.click()
    check("молчащая камера сначала считается включённой", dlg2._camera_on is True)
    for _ in range(dlg2.CAMERA_FRAME_GRACE_TICKS + 2):
        dlg2._draw_camera_preview()
    check("молчащая камера сама гаснет", dlg2._camera_on is False)
    check("и её трансляция останавливается", halted == [1], str(halted))
    check("кнопка отжата", dlg2.btn_camera.isChecked() is False)
    check("и предупреждение о тайманте показан",
          T("voice_camera_failed") in dlg2.info_label.text(), dlg2.info_label.text())


def test_camera_refusals() -> None:
    print("\n-- ГЧ: камера не может быть включена молча --")
    set_lang("RU")
    stub_probe()
    acc = make_account("refuse")

    dlg = _dialog(acc, start_camera=lambda index: {"ok": False, "reason": "busy"},
                  stop_camera=lambda: None)
    _join(dlg)
    dlg.btn_camera.click()
    check("отказ не оставляет камеру включённой", dlg._camera_on is False)
    check("кнопка вернулась в выключенное состояние", dlg.btn_camera.isChecked() is False)
    check("сказано про конфликт с демонстрацией",
          T("voice_camera_conflict") in dlg.info_label.text(), dlg.info_label.text())

    dlg2 = _dialog(acc, start_camera=lambda index: {"ok": False, "reason": "disabled"},
                   stop_camera=lambda: None)
    _join(dlg2)
    dlg2.btn_camera.click()
    check("запрет комнаты объяснён словами",
          T("voice_camera_denied") in dlg2.info_label.text(), dlg2.info_label.text())

    # No voice connection: the camera has nowhere to travel.
    calls: List[str] = []
    dlg3 = _dialog(acc, start_camera=lambda index: {"ok": True, "source": _Source(_frame())},
                   stop_camera=lambda: calls.append("start"))
    dlg3.btn_camera.setEnabled(True)
    dlg3.btn_camera.click()
    check("без входа в ГЧ камера не запускается",
          T("voice_camera_needs_voice") in dlg3.info_label.text(), dlg3.info_label.text())
    check("и хук комнаты не вызван", calls == [], str(calls))

    # Without the room window's hooks the button is inert, not misleading.
    dlg4 = _dialog(acc)
    _join(dlg4)
    dlg4.btn_camera.click()
    check("без транспорта кнопка честно сообщает об отказе",
          T("voice_camera_failed") in dlg4.info_label.text(), dlg4.info_label.text())
    check("и камера не считается включённой", dlg4._camera_on is False)
    check("и кнопка становится неактивной", dlg4.btn_camera.isEnabled() is False)


def test_roster_marker_for_everyone() -> None:
    print("\n-- ГЧ: значок камеры виден всем участникам --")
    set_lang("RU")
    stub_probe()
    acc = make_account("roster")
    dlg = _dialog(acc)
    _join(dlg)
    peer = {"sub": "state", "nid": "PEER1", "name": "Peer", "snpid": "SNP1",
            "speaking": False, "muted": False, "deafened": False, "voice_fx": False,
            "camera": True}
    dlg.apply_voice_event(dict(peer))
    check("участник с камерой помечен", any("камера" in t for t in _own_labels(dlg)), str(_own_labels(dlg)))

    # A state packet that does not mention the camera must not hide it: the
    # speaking flag changes on every syllable.
    dlg.apply_voice_event({"sub": "state", "nid": "PEER1", "name": "Peer",
                           "speaking": True, "muted": False, "deafened": False})
    check("камера не гаснет из-за пакета без этого поля",
          any("камера" in t for t in _own_labels(dlg)), str(_own_labels(dlg)))

    dlg.apply_voice_event(dict(peer, camera=False))
    check("выключенная камера убирает значок",
          not any("камера" in t for t in _own_labels(dlg)), str(_own_labels(dlg)))

    dlg.apply_voice_event(dict(peer, camera=True))
    dlg.apply_voice_event({"sub": "leave", "nid": "PEER1"})
    check("ушедший участник исчезает из списка",
          not any("PEER1" in str(dlg.participants.item(i).data(Qt.ItemDataRole.UserRole) or "")
                  for i in range(dlg.participants.count())))

    # Double-click opens what that member is broadcasting.
    watched: List[str] = []
    dlg._watch_share = lambda nid: watched.append(nid)
    dlg.apply_voice_event({"sub": "state", "nid": "PEER2", "name": "Peer2",
                           "speaking": False, "muted": False, "deafened": False,
                           "camera": True})
    row = next(i for i in range(dlg.participants.count())
               if dlg.participants.item(i).data(Qt.ItemDataRole.UserRole) == "PEER2")
    dlg._on_participant_activated(dlg.participants.item(row))
    check("двойной клик по имени открывает его трансляцию", watched == ["PEER2"], str(watched))

    # The room window can end the broadcast (host refusal, or a demonstration
    # took the slot) and the dialog must agree with it.
    dlg._camera_source = _Source(_frame())
    dlg._camera_on = True
    dlg._set_camera_ui(True)
    dlg.btn_camera.setChecked(True)
    before = len(dlg.events)
    dlg.camera_stopped()
    check("окно ГЧ узнаёт, что трансляция прекратилась", dlg.camera_running is False)
    check("кнопка камеры отжата", dlg.btn_camera.isChecked() is False)
    check("предпросмотр скрыт", dlg.cam_preview.isVisibleTo(dlg) is False)
    check("состояние с camera=False отправлено",
          len(dlg.events) > before and dlg.events[-1].get("camera") is False, str(dlg.events[-1:]))


# ── the room window's camera transport ───────────────────────────────────────
class _StubNetwork:
    def __init__(self) -> None:
        self.ops: List[Dict] = []
        self._loop = None

    def submit(self, op) -> None:
        self.ops.append(op)

    def __getattr__(self, name):
        # Widgets connect to signals a stub does not model; Qt needs the
        # attribute, and spelling out every signal here would only test the stub.
        if name.startswith("_"):
            raise AttributeError(name)

        class _Sig:
            def connect(self, *_a) -> None:
                pass

            def disconnect(self, *_a) -> None:
                pass

            def emit(self, *_a) -> None:
                pass

        return _Sig()


class _StubBoards:
    def handle_server_board(self, _payload):
        return None


class _GrabberSignal:
    def connect(self, *_a) -> None:
        pass

    def disconnect(self, *_a) -> None:
        pass

    def emit(self, *_a) -> None:
        pass


class _FakeGrabber:
    instances: List["_FakeGrabber"] = []

    def __init__(self, source, camera_index: int = 0, fps: int = 0, parent=None) -> None:
        self.source = source
        self.camera_index = int(camera_index)
        self.fps = int(fps)
        self.stopped = False
        # The room window subscribes before starting, so a capture that dies
        # (webcam unplugged) can stop the share instead of leaving a dead tile.
        self.failed = _GrabberSignal()
        _FakeGrabber.instances.append(self)

    def start(self) -> None:
        pass

    def stop(self) -> None:
        self.stopped = True


def _room_window(account: Account, *, is_host: bool, config: Optional[Dict] = None):
    from finet.ui.servers import ServerWindow

    service = ServerService(account, lambda _op: None)
    server = service.create_server(f"Room-{account.nid[:6]}-{is_host}")
    server["config"].update(config or {})
    server["is_host"] = is_host
    if not is_host:
        server["host_peer"] = "HOSTPEER"
        server["members"] = {"HOSTPEER": {"nid": "HOSTNID", "name": "Host", "snpid": "HOSTSNP"}}
    return ServerWindow(server, account, _StubNetwork(), service, _StubBoards())


def _patch_camera_stack(window) -> Dict[str, Any]:
    """Give the room window a capture stack it does not have to open."""
    import finet.ui.servers as ui_servers
    from finet.network.webrtc import screen as screen_mod

    saved_available = screen_mod.screen_capture_available
    saved_grabber = ui_servers.CameraGrabber
    source = _Source(_frame())
    screen_mod.screen_capture_available = lambda: True
    ui_servers.CameraGrabber = _FakeGrabber
    window._screen.build_capture = lambda **_kw: {  # type: ignore[assignment]
        "ok": True, "source": source, "video_track": object(),
        "mic_track": None, "system_track": None, "audio": [], "notes": [],
    }

    def restore() -> None:
        screen_mod.screen_capture_available = saved_available
        ui_servers.CameraGrabber = saved_grabber

    return {"restore": restore, "source": source}


def test_room_camera_transport() -> None:
    print("\n-- окно комнаты: камера идёт через трансляцию комнаты --")
    set_lang("RU")
    stub_probe()
    _FakeGrabber.instances.clear()

    acc = make_account("roomcam")
    window = _room_window(acc, is_host=True, config=OPEN)
    patch = _patch_camera_stack(window)
    dlg = _dialog(acc)
    _join(dlg)
    dlg._camera_source = patch["source"]
    dlg._camera_on = True
    window._voice_dialog = dlg
    try:
        result = window._start_room_camera(2)
        check("камера хоста запустилась", result.get("ok") is True, str(result))
        check("предпросмотр получает тот же источник, что и захват",
              result.get("source") is patch["source"])
        check("вебкамера открыта на выбранном индексе",
              bool(_FakeGrabber.instances) and _FakeGrabber.instances[-1].camera_index == 2,
              str([g.camera_index for g in _FakeGrabber.instances]))
        ops = [o for o in window.network.ops if o.get("op") == "screen_local_start"]
        check("хост публикует локально, без WebRTC-хопа к себе", len(ops) == 1, str(len(ops)))
        check("и объявляет это как камеру",
              bool(ops) and ops[0].get("kind") == svc.SHARE_CAMERA, str(ops[0] if ops else {}))
        check("без аудио: микрофон уже ведётся голосом",
              bool(ops) and ops[0].get("audio_labels") == [], str(ops[0] if ops else {}))
        check("комната знает, что сейчас идёт камера",
              window._share_kind == svc.SHARE_CAMERA)
        check("в чате написано, кто включил камеру",
              "включил камеру" in window.chat.toHtml(), window.chat.toHtml()[-160:])

        again = window._start_room_camera(0)
        check("повторный запуск не дублирует трансляцию",
              again.get("ok") is False and again.get("reason") == "busy", str(again))

        window._stop_room_camera()
        check("остановка гасит захват", _FakeGrabber.instances[-1].stopped is True)
        check("и освобождает слот",
              window._grabber is None and window._share_kind == svc.SHARE_SCREEN)
        check("окно ГЧ синхронизировано с остановкой", dlg.camera_running is False)

        # Turning the camera off once a screen share owns the slot must not kill
        # that share — the voice button only owns a camera.
        window._share_kind = svc.SHARE_SCREEN
        window._grabber = _FakeGrabber(patch["source"], camera_index=0, fps=5)
        window._stop_room_camera()
        check("выход камеры не трогает идущую демонстрацию",
              window._grabber is not None and window._grabber.stopped is False)
        window._stop_screen_share()
        check("а кнопка демонстрации её по-прежнему останавливает", window._grabber is None)
    finally:
        patch["restore"]()
        dlg.deleteLater()
        window.deleteLater()

    # A member's camera: announced with its kind, through the host.
    acc2 = make_account("membercam")
    member = _room_window(acc2, is_host=False, config=ADMINS_ONLY)
    patch2 = _patch_camera_stack(member)
    controls: List[Dict] = []
    member._screen_send_control = lambda op, **extra: controls.append({"op": op, **extra})  # type: ignore[assignment]

    def fake_start_broadcast(**kwargs):
        kwargs["announce"]([])
        return {"ok": True}

    member._screen.start_broadcast = fake_start_broadcast  # type: ignore[assignment]
    try:
        result = member._start_room_camera(0)
        check("участник комнаты «только админы» может включить камеру",
              result.get("ok") is True, str(result))
        starts = [c for c in controls if c.get("op") == svc.OP_START]
        check("OP_START доставляет вид трансляции",
              bool(starts) and starts[0].get("kind") == svc.SHARE_CAMERA, str(starts))
        check("объявление идёт хосту, а не всем сразу",
              len(controls) == 1, str(controls))
        member._stop_room_camera()
        check("участник тоже освобождает слот", member._share_kind == svc.SHARE_SCREEN)
    finally:
        patch2["restore"]()
        member.deleteLater()

    # The room's master switch stops a camera too.
    acc3 = make_account("offcam")
    off = _room_window(acc3, is_host=True, config={"screen_share_enabled": False})
    patch3 = _patch_camera_stack(off)
    try:
        result = off._start_room_camera(0)
        check("выключенные демонстрации выключают и камеру",
              result.get("ok") is False and result.get("reason") == "disabled", str(result))
        check("и ничего не публикуют", not [o for o in off.network.ops
                                            if o.get("op") == "screen_local_start"])
    finally:
        patch3["restore"]()
        off.deleteLater()


def test_voice_dialog_is_wired_to_the_room() -> None:
    print("\n-- окно ГЧ получает хуки от окна комнаты --")
    set_lang("RU")
    stub_probe()
    acc = make_account("wiring")
    window = _room_window(acc, is_host=True, config=OPEN)
    try:
        window._toggle_voice()
        dlg = window._voice_dialog
        check("окно ГЧ открыто", dlg is not None)
        if dlg is None:
            return
        check("оно умеет запускать камеру комнаты", callable(getattr(dlg, "_start_camera", None)))
        check("и останавливать", callable(getattr(dlg, "_stop_camera", None)))
        check("и открывать чужую трансляцию по двойному клику",
              callable(getattr(dlg, "_watch_share", None)))
        check("кнопка выхода есть в самом окне ГЧ", hasattr(dlg, "btn_leave"))
        dlg.joined_changed.emit(True)
        qt_app().processEvents()
        check("кнопка комнаты после входа предлагает выйти из ГЧ",
              window.btn_voice.text() == T("voice_leave"), window.btn_voice.text())
        dlg.joined_changed.emit(False)
        qt_app().processEvents()
        check("а после выхода снова предлагает войти",
              window.btn_voice.text() == T("voice_join"), window.btn_voice.text())
    finally:
        window.deleteLater()


def test_voice_window_survives_a_closed_loop() -> None:
    print("\n-- ГЧ: сеть остановлена, а окно ещё живёт --")
    set_lang("RU")
    stub_probe()
    acc = make_account("closedloop")
    dlg = _dialog(acc)
    loop = asyncio.new_event_loop()
    loop.close()
    dlg.network._loop = loop

    async def ready():
        return 1

    called: List[int] = []

    def tick() -> None:
        called.append(1)

    try:
        result = dlg._run_async(ready())
        check("корутина не уходит в закрытый loop", result is None, str(result))
        check("call_soon в закрытый loop не бросает", dlg._call_soon(tick) is False)
        check("...и колбэк не вызывается", not called, str(called))
        dlg.network._loop = None
        check("и без loop окно тоже не падает", dlg._run_async(ready()) is None)
    except Exception as exc:  # noqa: BLE001 - a raise out of here is the bug
        check("слот переживает закрытый loop", False, repr(exc))
    finally:
        dlg.network._loop = None
        dlg.close()
        dlg.deleteLater()
        flush(50)


def test_i18n_parity() -> None:
    print("\n-- локализация --")
    wanted = {
        "voice_leave", "voice_left", "voice_marker_camera", "voice_camera",
        "voice_camera_on", "voice_camera_hint", "voice_camera_on_hint",
        "voice_camera_preview", "voice_camera_off_info", "voice_camera_failed",
        "voice_camera_needs_voice", "voice_camera_conflict", "voice_camera_denied",
        "voice_camera_started", "voice_camera_stopped", "screen_live_camera",
        "screen_watch_camera", "screen_camera_title",
    }
    missing_ru = sorted(wanted - set(LANG_DICT["RU"]))
    missing_en = sorted(wanted - set(LANG_DICT["EN"]))
    check("все новые ключи есть в RU", not missing_ru, str(missing_ru))
    check("все новые ключи есть в EN", not missing_en, str(missing_en))
    differing = sorted(set(LANG_DICT["RU"]) ^ set(LANG_DICT["EN"]))
    check("RU и EN содержат одинаковые ключи", not differing, str(differing[:6]))
    set_lang("RU")
    check("«Выйти из ГЧ» по-русски", T("voice_leave") == "Выйти из ГЧ", T("voice_leave"))
    check("выход подтверждается по-русски", "ГЧ" in T("voice_left"), T("voice_left"))
    set_lang("EN")
    check("английский вариант тоже про голосовой чат",
          "voice" in T("voice_leave").lower(), T("voice_leave"))
    check("значок камеры виден и по-английски", "camera" in T("voice_marker_camera").lower(),
          T("voice_marker_camera"))
    set_lang("RU")


def main() -> int:
    qt_app()
    for fn in (
        test_camera_is_not_a_desktop,
        test_kind_travels_to_members,
        test_leave_button,
        test_camera_button_and_preview,
        test_camera_refusals,
        test_roster_marker_for_everyone,
        test_room_camera_transport,
        test_voice_dialog_is_wired_to_the_room,
        test_voice_window_survives_a_closed_loop,
        test_i18n_parity,
    ):
        fn()
    total = len(checks)
    failed = [label for label, ok in checks if not ok]
    print(f"\n{total - len(failed)}/{total} checks passed")
    for label in failed:
        print(f"  FAILED: {label}")
    print(f"RESULT: {'PASS' if not failed else 'FAIL'}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
