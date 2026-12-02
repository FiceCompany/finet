"""Sound and application-icon pickers.

The settings screen gained two things it must keep honest:

* sounds are split into notifications (up to 2 s) and calls (up to 13 s), each
  with an "add your own" button and a shipped default
  (``reg-notif-sound.ogg`` / ``reg-call-sound.ogg``); the call tone must not be
  selectable as a notification just because it sits in the same folder;
* the application icon is a real catalogue entry, applies to the whole process
  and can be replaced with the user's own picture, stored as a bare name under
  the writable data folder.

The outgoing ringback is fixed on purpose: it is a cellular-style tone, not a
setting.
"""
from __future__ import annotations

import os
import sys
import tempfile
import wave
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import finet.core.account as account_mod  # noqa: E402

account_mod.USERS_DIR = Path(tempfile.mkdtemp(prefix="finet-sounds-users-"))

from PyQt6.QtGui import QColor, QImage  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from finet.core.audio import (  # noqa: E402
    CALL_LIMIT_SECONDS,
    DEFAULT_CALL_SOUND,
    DEFAULT_NOTIFY_SOUND,
    NOTIFY_LIMIT_SECONDS,
    RINGBACK_SOUND,
    audio_duration_seconds,
    import_custom_sound,
    sounds_in,
    validate_sound,
)
from finet.core.config import APP_ICONS_DIR, SOUNDS_DIR, ensure_runtime_dirs  # noqa: E402
from finet.ui.app_icon import (  # noqa: E402
    DEFAULT_ICON_TOKEN,
    apply_app_icon,
    icon_catalogue,
    icon_path,
    import_custom_icon,
    load_icon,
)
from finet.ui.i18n import LANG_DICT, set_lang  # noqa: E402
from finet.ui.widgets.audio import RingbackTone, ringback_path  # noqa: E402

_APP = QApplication.instance() or QApplication(sys.argv)
checks: list[tuple[str, bool]] = []
_seq = 0


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    suffix = f"  ({detail})" if detail else ""
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{suffix}")


def make_account(name: str = "ui"):
    global _seq
    _seq += 1
    return account_mod.register_account(f"{name}{_seq}", "pw", "#88aaff", "Verdana", "Verdana")


def write_wav(path: Path, seconds: float) -> Path:
    rate = 8000
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x00\x00" * int(rate * seconds))
    return path


def test_defaults() -> None:
    print("\n-- the shipped tones --")
    ensure_runtime_dirs()
    notify = SOUNDS_DIR / DEFAULT_NOTIFY_SOUND
    call = SOUNDS_DIR / DEFAULT_CALL_SOUND
    check("the notification default is installed", notify.is_file(), str(notify))
    check("the call default is installed", call.is_file(), str(call))
    check("the notification default fits two seconds",
          validate_sound(notify, NOTIFY_LIMIT_SECONDS)[0])
    check("the call default fits thirteen seconds",
          validate_sound(call, CALL_LIMIT_SECONDS)[0])
    check("the call default does not fit a notification",
          not validate_sound(call, NOTIFY_LIMIT_SECONDS)[0])
    check("the defaults are named as briefed",
          DEFAULT_NOTIFY_SOUND == "reg-notif-sound.ogg"
          and DEFAULT_CALL_SOUND == "reg-call-sound.ogg")
    check("both defaults are always offered", {
        DEFAULT_NOTIFY_SOUND, DEFAULT_CALL_SOUND
    } <= set(sounds_in(SOUNDS_DIR)))

    ringback = ringback_path()
    check("the ringback tone is available", ringback is not None and ringback.is_file())
    if ringback is not None:
        check("the ringback tone loops a cellular cadence",
              4.5 <= audio_duration_seconds(ringback) <= 5.5,
              f"{audio_duration_seconds(ringback):.2f}s")
    check("the ringback file is the fixed shipped one", RINGBACK_SOUND == "ringback.wav")


def test_custom_sounds(tmp: Path) -> None:
    print("\n-- adding your own sound --")
    short = write_wav(tmp / "Мой звонок.wav", 1.0)
    name = import_custom_sound(short, "notify", tmp / "sounds")
    check("the copy gets a bare stored name", Path(name).name == name, name)
    check("the copy lands in the sounds folder", (tmp / "sounds" / name).is_file())
    check("a non-ASCII stem still becomes a bare name",
          "/" not in name and "\\" not in name and name.endswith(".wav"), name)
    check("the copy is selectable", validate_sound(tmp / "sounds" / name, NOTIFY_LIMIT_SECONDS)[0])
    again = import_custom_sound(short, "notify", tmp / "sounds")
    check("importing the same file twice keeps both", again != name, f"{name} / {again}")


def test_icon_catalogue(tmp: Path) -> None:
    print("\n-- the application icon --")
    tokens = [token for token, _label, _path in icon_catalogue()]
    check("the shipped logo is in the catalogue", DEFAULT_ICON_TOKEN in tokens)
    check("the empty token loads the logo", not load_icon("").isNull())
    check("the New Black icon ships in the catalogue", "logo-icon-newblack.png" in tokens, str(tokens))
    check("New Black loads as an icon", not load_icon("logo-icon-newblack.png").isNull())

    source = tmp / "my-icon.png"
    image = QImage(64, 64, QImage.Format.Format_ARGB32)
    image.fill(QColor("#00ff41"))
    check("the test picture was written", image.save(str(source), "PNG"))

    token = import_custom_icon(source)
    check("a custom icon gets a custom token", token.startswith("custom:"), token)
    check("the custom icon is stored under the data folder",
          (APP_ICONS_DIR / token.split(":", 1)[1]).is_file())
    check("the custom icon appears in the catalogue", token in [
        t for t, _l, _p in icon_catalogue()
    ])
    check("the custom icon loads", not load_icon(token).isNull())
    broken = tmp / "not-an-image.png"
    broken.write_bytes(b"not a picture")
    try:
        import_custom_icon(broken)
        refused = False
    except ValueError:
        refused = True
    check("a file that is not an image is refused", refused)


def test_pickers() -> None:
    print("\n-- the settings pickers --")
    from finet.ui.hub import SettingsTab

    set_lang("RU")
    account = make_account()
    tab = SettingsTab(account, "pw")
    try:
        labels = {token for token in (
            tab.app_icon.itemData(i) for i in range(tab.app_icon.count())
        )}
        check("the icon picker is populated", DEFAULT_ICON_TOKEN in labels, str(labels))
        notify_names = [tab.notify.itemText(i) for i in range(tab.notify.count())]
        call_names = [tab.call_sound.itemText(i) for i in range(tab.call_sound.count())]
        check("the notification picker offers its default",
              DEFAULT_NOTIFY_SOUND in notify_names, str(notify_names))
        check("the call picker offers its default",
              DEFAULT_CALL_SOUND in call_names, str(call_names))
        check("the call tone is not offered as a notification",
              DEFAULT_CALL_SOUND not in notify_names, str(notify_names))
        check("the notification default is selectable",
              tab.notify.findText(DEFAULT_NOTIFY_SOUND) >= 0)
        check("each picker has an add-your-own button",
              tab.btn_icon is not None
              and tab.btn_notify_add.text() == tab.btn_call_add.text() != "")
        check("opening the tab is not an unsaved change", tab.unsaved.dirty is False)
    finally:
        tab.deleteLater()

    for key in ("app_icon", "app_icon_add", "app_icon_bad", "call_sound",
                "sound_add", "sound_pick_title", "sound_too_long", "sound_bad"):
        ru = LANG_DICT["RU"].get(key, "")
        en = LANG_DICT["EN"].get(key, "")
        check(f"i18n key {key} exists in RU and EN", bool(ru) and bool(en), f"{ru!r} / {en!r}")


def test_icon_applied_and_saved() -> None:
    print("\n-- the icon really changes --")
    account = make_account()
    source = Path(tempfile.mkdtemp(prefix="finet-icon-src-")) / "icon.png"
    image = QImage(32, 32, QImage.Format.Format_ARGB32)
    image.fill(QColor("#ff0044"))
    image.save(str(source), "PNG")
    token = import_custom_icon(source)
    account_mod.update_mutable_profile(account, "pw", app_icon=token)
    check("the chosen icon is stored on the account", account.app_icon == token)

    icon = apply_app_icon(_APP, account)
    check("the application icon is applied", not icon.isNull())
    check("the application reports the chosen icon", not _APP.windowIcon().isNull())

    from finet.core.account import login_account
    again = login_account(account_mod.account_path(account.name), "pw")
    check("the icon survives a restart", again.app_icon == token, again.app_icon)


def test_new_icons_are_rounded() -> None:
    print("\n-- new icons keep the rounded tile shape --")
    source = Path(tempfile.mkdtemp(prefix="finet-round-src-")) / "flat.png"
    image = QImage(40, 40, QImage.Format.Format_ARGB32)
    image.fill(QColor("#cc3366"))
    image.save(str(source), "PNG")
    token = import_custom_icon(source)
    stored = QImage(str(icon_path(token)))

    def alpha(picture, x: int, y: int) -> int:
        return (picture.pixel(x, y) >> 24) & 0xFF

    check("a new icon is stored as a square tile",
          stored.width() == 256 and stored.height() == 256,
          f"{stored.width()}x{stored.height()}")
    check("its corners are transparent",
          alpha(stored, 0, 0) == 0 and alpha(stored, 255, 255) == 0)
    check("its middle stays opaque", alpha(stored, 128, 128) == 255)

    small = load_icon(token).pixmap(64, 64).toImage()
    check("a small render is rounded too",
          alpha(small, 0, 0) == 0 and alpha(small, 32, 32) == 255)
    shipped = load_icon(DEFAULT_ICON_TOKEN).pixmap(64, 64).toImage()
    check("the shipped logo is left as shipped", alpha(shipped, 0, 0) == 255)


def test_plain_save_does_not_restyle() -> None:
    print("\n-- saving settings leaves the look alone --")
    from PyQt6.QtWidgets import QMessageBox

    from finet.ui import hub as hub_mod
    from finet.ui.hub import SettingsTab

    account = make_account()
    tab = SettingsTab(account, "pw")
    calls = {"theme": 0, "font": 0}
    real_theme = hub_mod.apply_theme
    real_font = hub_mod.apply_interface_font

    def counted_theme(*args, **kwargs):
        calls["theme"] += 1
        return real_theme(*args, **kwargs)

    def counted_font(*args, **kwargs):
        calls["font"] += 1
        return real_font(*args, **kwargs)

    real_information = QMessageBox.information
    hub_mod.apply_theme = counted_theme
    hub_mod.apply_interface_font = counted_font
    QMessageBox.information = staticmethod(lambda *a, **k: None)
    try:
        tab._save()
        check("an ordinary save does not touch the stylesheet",
              calls == {"theme": 0, "font": 0}, str(calls))

        tab.theme.setCurrentIndex((tab.theme.currentIndex() + 1) % tab.theme.count())
        tab._save()
        check("a theme change is not applied inside the save slot",
              calls == {"theme": 0, "font": 0}, str(calls))
        _APP.processEvents()
        check("the theme is applied right after the save returns",
              calls["theme"] == 1 and calls["font"] == 1, str(calls))
        check("the saved theme reached the account",
              tab._applied_theme == account.theme, account.theme)
    finally:
        hub_mod.apply_theme = real_theme
        hub_mod.apply_interface_font = real_font
        QMessageBox.information = real_information
        real_theme(_APP, "Darkness")
        tab.deleteLater()


def test_ringback() -> None:
    print("\n-- the fixed outgoing ringback --")
    tone = RingbackTone()
    tone.start()
    check("the ringback starts", tone.is_active)
    tone.stop()
    check("the ringback stops on answer or hang-up", not tone.is_active)
    tone.stop()
    check("stopping twice is harmless", not tone.is_active)


def test_stored_settings() -> None:
    print("\n-- the sound choices are account settings --")
    account = make_account()
    account_mod.update_mutable_profile(
        account, "pw", notify_sound="custom-notify.wav", call_sound="custom-call.wav"
    )
    check("the notification choice is stored", account.notify_sound == "custom-notify.wav")
    check("the call choice is stored", account.call_sound == "custom-call.wav")
    account_mod.update_mutable_profile(account, "pw", notify_sound="../../evil.ogg")
    check("a path is not accepted as a sound name",
          account.notify_sound == "custom-notify.wav", account.notify_sound)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_defaults()
        test_custom_sounds(tmp)
        test_icon_catalogue(tmp)
        test_pickers()
        test_icon_applied_and_saved()
        test_new_icons_are_rounded()
        test_plain_save_does_not_restyle()
        test_ringback()
        test_stored_settings()
    failed = sum(1 for _, ok in checks if not ok)
    print(f"\n{len(checks) - failed}/{len(checks)} checks passed")
    print(f"RESULT: {'FAIL' if failed else 'PASS'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
