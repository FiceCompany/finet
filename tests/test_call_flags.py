"""Regression tests for call mute/deafen state and live-roster updates.

Covers the bugs fixed in this round:
  * the Mute button did nothing because a microphone opened *after* the user
    muted started unmuted,
  * "deafen" was inverted and did not mute the microphone,
  * the peer never learned about a mute/deafen change,
  * the Fi.Connections roster only refreshed after a command, not when a
    member came online,
  * the new UI strings must exist in both language tables.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from finet.core.e2ee import public_key_b64  # noqa: E402
from finet.network.protocols import t2t as t2t_proto  # noqa: E402
from finet.network.thread import NetworkThread  # noqa: E402
from finet.services.t2t_service import T2TService  # noqa: E402
from finet.ui.i18n import LANG_DICT, T  # noqa: E402


def check(label: str, passed: bool, detail: str = "") -> None:
    suffix = f"  ({detail})" if detail else ""
    print(("PASS" if passed else "FAIL"), "-", label + suffix)
    if not passed:
        check.failed += 1


check.failed = 0  # type: ignore[attr-defined]

_APP = None


def app():
    global _APP
    from PyQt6.QtWidgets import QApplication

    if _APP is None:
        _APP = QApplication.instance() or QApplication(sys.argv)
    return _APP


def test_call_state_on_the_wire() -> None:
    print("\n-- call flags: protocol --")
    packet = t2t_proto.make_call_signal(
        "call_state", call_id="call-1", muted=True, deafened=False
    )
    payload = packet["payload"]
    check("call_state carries the microphone flag", payload.get("muted") is True)
    check("call_state carries the speaker flag", payload.get("deafened") is False)

    offer = t2t_proto.make_call_signal("call_offer", call_id="call-1", sdp="v=0")
    check(
        "offer/answer packets stay free of flag fields",
        "muted" not in offer["payload"] and "deafened" not in offer["payload"],
    )

    from tempfile import TemporaryDirectory
    priv_a = os.urandom(32)
    priv_b = os.urandom(32)
    pub_a = public_key_b64(priv_a)
    pub_b = public_key_b64(priv_b)
    prof_a = {"nid": "NID_CALL_A", "linklocal": "LLA", "name": "Alice", "ecdh_pub": pub_a}
    prof_b = {"nid": "NID_CALL_B", "linklocal": "LLB", "name": "Bob", "ecdh_pub": pub_b}
    acc_a = SimpleNamespace(ecdh_pub=pub_a, nid="NID_CALL_A", linklocal="LLA", downloads_dir="", blocked_nids=[], public_profile=lambda include_media=False: dict(prof_a))
    acc_b = SimpleNamespace(ecdh_pub=pub_b, nid="NID_CALL_B", linklocal="LLB", downloads_dir="", blocked_nids=[], public_profile=lambda include_media=False: dict(prof_b))
    with TemporaryDirectory() as tmp:
        svc_a = T2TService(acc_a, lambda _event: None, None, private_material=priv_a, key_pins_path=Path(tmp) / "a.json")
        svc_b = T2TService(acc_b, lambda _event: None, None, private_material=priv_b, key_pins_path=Path(tmp) / "b.json")
        svc_a.remember_profile(prof_b)
        packet["payload"]["sender"] = dict(prof_a)
        sealed = svc_a.seal_call_signal(dict(packet, payload=dict(packet["payload"])), "enet", "NID_CALL_B")
        handled = svc_b.handle_packet("peer", sealed)
        check(
            "the service routes sealed call_state instead of dropping it",
            bool(handled)
            and handled.get("kind") == "call_state"
            and handled["payload"].get("deafened") is False,
        )
        check("unencrypted call_state is refused", svc_b.handle_packet("peer", packet) is None)
        check("unencrypted call_offer is refused", svc_b.handle_packet("peer", offer) is None)


def test_voice_session_flags() -> None:
    print("\n-- call flags: VoiceSession --")
    from finet.network.webrtc.session import VoiceSession

    flags: list[dict] = []

    async def run() -> None:
        session = VoiceSession("call-flags", lambda _sig: None, on_flags=flags.append)
        real_pc = session.pc
        if real_pc is not None:
            await real_pc.close()

        class Track:
            muted = False

            def stop(self) -> None:
                pass

        class StubPC:
            def __init__(self) -> None:
                self.track = None

            def addTrack(self, track) -> None:
                self.track = track

            async def close(self) -> None:
                pass

        session.pc = StubPC()
        session._local_track_factory = lambda: Track()
        session._owns_local_track = False

        # The user mutes before the microphone finishes opening.
        session.set_muted(True)
        opened = session._ensure_local_audio()
        check(
            "a microphone opened while muted starts muted",
            opened and session.local_audio_track.muted is True,
        )

        session.set_muted(False)
        check(
            "unmuting reaches both the session and the live track",
            session.muted is False and session.local_audio_track.muted is False,
        )

        session.set_deafened(True)
        check(
            "deafening also mutes the microphone",
            session.deafened and session.muted and session.local_audio_track.muted,
        )

        session.set_deafened(False)
        check(
            "un-deafening restores both the speakers and the microphone",
            not session.deafened
            and not session.muted
            and not session.local_audio_track.muted,
        )

        check(
            "every change reaches the signalling callback",
            flags
            == [
                {"muted": True, "deafened": False, "recording": False},
                {"muted": False, "deafened": False, "recording": False},
                {"muted": True, "deafened": True, "recording": False},
                {"muted": False, "deafened": False, "recording": False},
            ],
            str(flags),
        )
        await session.close(send_signal=False)

    asyncio.run(run())


def test_call_dialog_controls() -> None:
    print("\n-- call flags: dialog --")
    app()
    from finet.ui.t2t import CallDialog

    dialog = CallDialog()
    calls: list[tuple[str, bool]] = []
    dialog.on_mute = lambda value: calls.append(("mute", bool(value)))
    dialog.on_deafen = lambda value: calls.append(("deafen", bool(value)))
    dialog.set_state("active", "Bob")

    dialog.btn_mute.setChecked(True)
    check(
        "Mute me mutes without touching the speakers",
        dialog.btn_mute.isChecked()
        and not dialog.btn_deafen.isChecked()
        and calls[-1] == ("mute", True),
    )

    dialog.btn_deafen.setChecked(True)
    check(
        "Mute sound and me too keeps the microphone off",
        dialog.btn_mute.isChecked() and calls[-1] == ("deafen", True),
    )

    dialog.btn_deafen.setChecked(False)
    check(
        "un-deafening turns the microphone back on",
        not dialog.btn_mute.isChecked()
        and calls[-2:] == [("mute", False), ("deafen", False)],
        str(calls[-2:]),
    )

    dialog.btn_mute.setChecked(True)
    dialog.btn_deafen.setChecked(True)
    dialog.btn_mute.setChecked(False)
    check(
        "unmuting while deafened also un-deafens",
        not dialog.btn_deafen.isChecked()
        and calls[-2:] == [("deafen", False), ("mute", False)],
        str(calls[-2:]),
    )

    dialog.set_remote_flags(True, False)
    check(
        "the peer's microphone state is shown",
        dialog.remote_state_label.text() == T("call_remote_mic_off", name="Bob"),
        dialog.remote_state_label.text(),
    )
    dialog.set_remote_flags(True, True)
    shown = dialog.remote_state_label.text()
    check(
        "the peer's deafen state is shown alongside it",
        T("call_remote_sound_off", name="Bob") in shown
        and T("call_remote_mic_off", name="Bob") in shown,
        shown,
    )
    dialog.set_state("idle")
    check(
        "ending the call clears the peer state",
        dialog.remote_state_label.text() == "",
        dialog.remote_state_label.text(),
    )
    dialog.close()


def test_pending_call_state_is_cleared() -> None:
    print("\n-- call flags: a ring that ends leaves no pending call --")
    from finet.ui.t2t import T2TView

    class FakeTimer:
        def __init__(self) -> None:
            self.stopped = 0

        def stop(self) -> None:
            self.stopped += 1

    class FakeCallView:
        current_mode = "enet"

        def __init__(self) -> None:
            self.chat: list[str] = []
            self.sent: list[tuple] = []
            self.ui: list[str] = []
            self.accepted = None
            self._call = None
            self._pending_call_payload = None
            self._pending_call_ice: dict[str, list] = {}
            self._call_target_mode = ""
            self._call_target_value = ""
            self._call_timeout = FakeTimer()
            self._ringback = FakeTimer()
            self._call_stats_timer = FakeTimer()
            self.network = SimpleNamespace(_loop=None)

        def _set_call_ui(self, state: str, name: str | None = None) -> None:
            self.ui.append(state)

        def _stop_ringtone(self) -> None:
            pass

        def _submit_signal(self, packet, mode, target) -> None:
            self.sent.append((packet, mode, target))

        def _post_coroutine(self, coro) -> None:
            coro.close()

        def _accept_call(self, payload: dict) -> None:
            self.accepted = payload
            self._call = None

        def _hangup(self, announce: bool = True) -> None:
            T2TView._hangup(self, announce=announce)

    timed_out = FakeCallView()
    timed_out._pending_call_payload = {"call_id": "c1"}
    timed_out._pending_call_ice = {"c1": ["ice"], "other": ["x"]}
    timed_out._call_target_mode = "enet"
    timed_out._call_target_value = "peer"
    T2TView._call_timed_out(timed_out)
    check("a timed-out ring clears the pending offer",
          timed_out._pending_call_payload is None)
    check("a timed-out ring forgets its buffered ICE",
          "c1" not in timed_out._pending_call_ice)
    check("a timed-out ring returns the window to idle", timed_out.ui[-1] == "idle")
    check("a timed-out ring stops the 30 s timer",
          timed_out._call_timeout.stopped == 1)
    check("a timed-out ring does not leave a stale target",
          timed_out._call_target_mode == "" and timed_out._call_target_value == "")

    rejected = FakeCallView()
    rejected._pending_call_payload = {"call_id": "c2", "sender": {"nid": "peer"}}
    rejected._pending_call_ice = {"c2": ["ice"]}
    T2TView._reject_pending_call(rejected)
    check("a rejected ring clears the pending offer",
          rejected._pending_call_payload is None)
    check("a rejected ring forgets its buffered ICE",
          "c2" not in rejected._pending_call_ice)
    check("a rejected ring returns the window to idle", rejected.ui[-1] == "idle")
    check("a rejected ring does not send through a dead loop",
          rejected.sent == [], str(rejected.sent))

    failed = FakeCallView()
    failed._pending_call_payload = {"call_id": "c3"}
    failed._pending_call_ice = {"c3": ["ice"]}
    T2TView._accept_pending_call(failed)
    check("accepting a ring really offered it", failed.accepted == {"call_id": "c3"})
    check("a failed accept clears the pending offer",
          failed._pending_call_payload is None)
    check("a failed accept forgets its buffered ICE",
          "c3" not in failed._pending_call_ice)
    check("a failed accept returns the window to idle", failed.ui[-1] == "idle")

    hung_up = FakeCallView()
    hung_up._pending_call_payload = {"call_id": "c4"}
    hung_up._pending_call_ice = {"c4": ["ice"]}
    T2TView._hangup(hung_up, announce=False)
    check("hanging up clears a ringing offer", hung_up._pending_call_payload is None)
    check("hanging up forgets its buffered ICE",
          "c4" not in hung_up._pending_call_ice)
    check("a silent hangup does not add a second 'Hung up' line",
          hung_up.chat == [], str(hung_up.chat))


def test_roster_signature() -> None:
    print("\n-- call flags: live roster --")

    def snapshot(online: bool, name: str = "Bob") -> dict:
        return {
            "active": "FNC-1",
            "networks": [
                {
                    "id": "FNC-1",
                    "name": "Home",
                    "owner_nid": "A",
                    "members": [
                        {"nid": "A", "name": "Alice", "online": True},
                        {"nid": "B", "name": name, "online": online},
                    ],
                }
            ],
        }

    offline = NetworkThread._connections_signature(snapshot(False))
    check(
        "the roster signature notices a member coming online",
        offline != NetworkThread._connections_signature(snapshot(True)),
    )
    check(
        "the roster signature notices a renamed member",
        offline != NetworkThread._connections_signature(snapshot(False, "Robert")),
    )
    check(
        "an unchanged roster produces the same signature",
        offline == NetworkThread._connections_signature(snapshot(False)),
    )


def test_new_strings_exist() -> None:
    print("\n-- call flags: strings --")
    keys = [
        "refresh_hint", "refreshing", "member_self", "member_message",
        "member_select_hint", "member_online", "member_offline",
        "member_encrypted", "copy_nid", "call_mute_me", "call_mute_me_on",
        "call_mute_me_hint", "call_mute_all", "call_mute_all_on",
        "call_mute_all_hint", "call_remote_mic_off", "call_remote_sound_off",
    ]
    for lang in ("RU", "EN"):
        missing = [key for key in keys if not LANG_DICT[lang].get(key)]
        check(f"[{lang}] every new label is translated", not missing, str(missing))


def main() -> int:
    test_call_state_on_the_wire()
    test_voice_session_flags()
    test_call_dialog_controls()
    test_pending_call_state_is_cleared()
    test_roster_signature()
    test_new_strings_exist()
    print()
    print(
        "Call flag checks complete:",
        "ALL PASS" if check.failed == 0 else f"{check.failed} FAILED",
    )
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
