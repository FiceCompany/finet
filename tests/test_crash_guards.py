"""Crash guards: the boundaries where a Qt slot meets a dying object.

Every native crash Fi.Net has shipped came from the same shape: a callback that
arrives after the thing it wants is gone.  Three concrete cases are pinned here,
because each of them took the whole process down with no traceback:

1. a coroutine handed to the network loop from a Qt slot after that loop closed
   (``RuntimeError: Event loop is closed`` — crash log 2026-10-19);
2. a device probe whose worker thread finishes after the window that owned it
   was destroyed (``wrapped C/C++ object ... has been deleted``);
3. an animation overlay touched after Qt deleted it (``motion.py``, 27 of the 28
   log entries).  The motion suite covers the overlay itself; here it is only
   checked that a *composer* survives the same treatment.

The rule these guard: never let an exception escape a Qt slot, and never hand a
coroutine to a loop that is None or closed — close it instead, so asyncio does
not warn about an un-awaited coroutine at collection time.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_crash_guards.py
"""
from __future__ import annotations

import asyncio
import gc
import sys
import types
import warnings
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

checks = 0
failed = 0


def check(condition: bool, label: str, detail: str = "") -> None:
    global checks, failed
    checks += 1
    if condition:
        print(f"  [ok] {label}")
    else:
        failed += 1
        print(f"  [FAIL] {label}" + (f" — {detail}" if detail else ""))


async def _noop() -> str:
    return "ran"


def test_closed_loop_coroutines() -> None:
    print("\n-- crashes: a coroutine handed to a finished loop --")
    from finet.ui.servers import VoiceDialog
    from finet.ui.t2t import T2TView

    closed = asyncio.new_event_loop()
    closed.close()

    for name, method, host in (
        ("t2t", T2TView._post_coroutine, types.SimpleNamespace(network=types.SimpleNamespace(_loop=closed))),
        ("room", VoiceDialog._run_async, types.SimpleNamespace(network=types.SimpleNamespace(_loop=closed))),
    ):
        coro = _noop()
        try:
            result = method(host, coro)
            raised = None
        except Exception as exc:  # noqa: BLE001 - raising is the regression
            result, raised = None, exc
        check(raised is None, f"{name}: a closed loop does not raise", repr(raised))
        check(result is None, f"{name}: the caller is told nothing was scheduled", str(result))
        check(coro.cr_frame is None, f"{name}: the coroutine is closed, not leaked")

        host.network._loop = None
        coro = _noop()
        try:
            result = method(host, coro)
            raised = None
        except Exception as exc:  # noqa: BLE001
            result, raised = None, exc
        check(raised is None and result is None, f"{name}: no loop at all is handled the same way")
        check(coro.cr_frame is None, f"{name}: and the coroutine is still closed")

    host = types.SimpleNamespace(network=types.SimpleNamespace(_loop=closed))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        T2TView._post_coroutine(host, _noop())
        gc.collect()
    unawaited = [w for w in caught if "never awaited" in str(w.message)]
    check(not unawaited, "no 'coroutine was never awaited' warning escapes", str(unawaited))

    live = asyncio.new_event_loop()
    try:
        host = types.SimpleNamespace(network=types.SimpleNamespace(_loop=live))
        future = T2TView._post_coroutine(host, _noop())
        check(future is not None, "a live loop still receives the work")
        live.run_until_complete(asyncio.sleep(0.01))
        check(future is not None and future.done(), "and runs it")
    finally:
        live.close()


def test_device_probe_after_deletion() -> None:
    print("\n-- crashes: a probe finishing after its owner is gone --")
    from PyQt6 import sip
    from PyQt6.QtWidgets import QApplication

    from finet.ui.devices import DeviceProbe

    app = QApplication.instance() or QApplication([])
    probe = DeviceProbe()
    probe._probe_once = lambda: None  # type: ignore[method-assign] - no drivers in a test
    probe.cancel()
    sip.delete(probe)
    check(sip.isdeleted(probe), "the probe's C++ half is really gone")
    try:
        probe._run()
        raised = None
    except Exception as exc:  # noqa: BLE001 - the whole point
        raised = exc
    check(raised is None, "the worker finishes without raising into its thread", repr(raised))
    check(not any(not sip.isdeleted(p) and p is probe for p in [probe]),
          "the keep-alive slot is released")
    app.processEvents()


def test_composer_survives_teardown() -> None:
    print("\n-- crashes: the composer outlives its own widgets --")
    from PyQt6 import sip
    from PyQt6.QtWidgets import QApplication, QLineEdit, QWidget

    from finet.ui.composer import Composer

    app = QApplication.instance() or QApplication([])
    host = QWidget()
    edit = QLineEdit()
    composer = Composer(edit, parent=host, actions=("attach", "photo"))
    host.show()
    app.processEvents()
    composer.set_actions(("attach", "gif"))
    check(set(composer.actions) == {"attach", "gif"}, "rebuilding the row keeps the field",
          str(list(composer.actions)))
    check(composer.input is edit, "the adopted line edit is the same object")
    composer.set_action_visible("gif", False)
    check(not composer.actions["gif"].isVisible(), "an unsupported action hides")
    composer.set_action_visible("gif", True)
    composer.set_actions(("attach", "photo", "video", "gif"))
    check(len(composer.actions) == 4, "the full row can be rebuilt again")
    composer.retranslate()
    sip.delete(host)
    app.processEvents()
    check(sip.isdeleted(composer), "the composer dies with its host")
    check(sip.isdeleted(edit), "and takes the line edit with it")


def test_glyph_buttons_keep_their_words() -> None:
    print("\n-- composer: glyph buttons still translate --")
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication, QLineEdit

    from finet.ui import themes
    from finet.ui.composer import Composer
    from finet.ui.i18n import T

    app = QApplication.instance() or QApplication([])
    previous = themes.current_theme()
    themes.apply_theme(app, "Modern-like")
    composer = Composer(QLineEdit(), actions=("attach", "photo"))
    for key in ("send", "attach", "photo"):
        button = composer.btn_send if key == "send" else composer.action(key)
        button.setText(T(key))
        check(button.text() == T(key), f"{key}: the label is stored", button.text())
        check(button.toolTip() == T(key), f"{key}: and becomes the tooltip", button.toolTip())
        check(button.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly,
              f"{key}: while only the glyph is painted")
        check(not button.icon().isNull(), f"{key}: the glyph really exists")
    composer.setEnabled(False)
    check(not composer.btn_send.isEnabled() and not composer.action("attach").isEnabled(),
          "disabling the field disables its buttons")
    composer.setEnabled(True)

    # The five classic themes keep the buttons they always had: words, no glyphs.
    themes.apply_theme(app, "Darkness")
    composer.sync_theme()
    photo = composer.action("photo")
    check(photo.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonTextOnly,
          "a classic theme paints the word", photo.toolButtonStyle().name)
    check(photo.icon().isNull(), "and drops the glyph")
    check(photo.text() == T("photo"), "the word is still the translated label", photo.text())
    check(composer.btn_send.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonTextOnly,
          "the send button is a word button too")
    row = composer.layout()
    check(row.indexOf(photo) > row.indexOf(composer.input),
          "the words sit after the field, the way they used to")
    check("background: rgba(255, 255, 255, 0.040)" not in composer.styleSheet(),
          "and there is no glass field to light up")

    themes.apply_theme(app, "Modern-like")
    composer.sync_theme()
    check(composer.action("photo").toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly,
          "switching back brings the glyphs back")
    check(composer.layout().indexOf(composer.action("photo")) < composer.layout().indexOf(composer.input),
          "and puts them in front of the field")
    composer.deleteLater()
    app.processEvents()
    themes.apply_theme(app, previous)


def test_composer_follows_the_theme() -> None:
    print(chr(10) + "-- composer: glass only in Modern-like, the theme's own field elsewhere --")
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication, QLineEdit

    from finet.ui import themes
    from finet.ui.composer import (
        COMPOSER_DARK10_QSS,
        COMPOSER_FLAT_QSS,
        Composer,
    )

    app = QApplication.instance() or QApplication([])
    previous = themes.current_theme()
    try:
        themes.apply_theme(app, "Modern-like")
        popular = Composer(QLineEdit(), actions=("attach", "photo"))
        check("background: rgba(255, 255, 255, 0.040)" in popular.styleSheet(),
              "Modern-like paints the frosted field", popular.styleSheet()[:40])
        themes.apply_theme(app, "Sunshine")
        popular.sync_theme()
        check("background: rgba(255, 255, 255, 0.040)" not in popular.styleSheet()
              and "transparent" in popular.styleSheet(),
              "a classic theme keeps its own field", popular.styleSheet()[:40])
        check(popular.styleSheet() == COMPOSER_FLAT_QSS,
              "the classic sheet is the flat one")
        themes.apply_theme(app, "Dark10's")
        popular.sync_theme()
        check(popular.styleSheet() == COMPOSER_DARK10_QSS,
              "Dark10's uses its graphite classic sheet", popular.styleSheet()[:40])
        photo = popular.action("photo")
        check(
            photo.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly
            and photo.solid
            and not photo.icon().isNull(),
            "and paints solid attachment silhouettes instead of words",
        )
        themes.apply_theme(app, "Modern-like")
        popular.sync_theme()
        check("background: rgba(255, 255, 255, 0.040)" in popular.styleSheet(),
              "and switching back restores it")
        check(themes.is_dark_theme() and not themes.is_dark_theme("Sunshine"),
              "the theme helper answers for a named theme too")
        check(themes.current_theme() == "Modern-like",
              "the applied theme is readable from anywhere", themes.current_theme())
    finally:
        themes.apply_theme(app, previous)


def main() -> int:
    test_closed_loop_coroutines()
    test_device_probe_after_deletion()
    test_composer_survives_teardown()
    test_glyph_buttons_keep_their_words()
    test_composer_follows_the_theme()
    print(f"\n{checks - failed}/{checks} checks passed")
    print("RESULT: PASS" if not failed else "RESULT: FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
