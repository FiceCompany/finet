"""Modern-like motion: scoped to its own theme, and cleaned up on switching.

Qt stylesheets cannot express transitions, so the WebUI feel lives in
``finet.ui.motion``: a fading tab page, a gliding accent underline, button
ripples and hover highlights, keyboard focus rings, a gliding jump to an old
message, fade-in dialogs, menus and drop-down lists, and a breathing link dot.
These checks pin two things a regression would quietly break: the animations
exist for Modern-like, and none of their overlays survive a switch to a
classic theme.
"""
import os
import sys
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from PyQt6 import sip  # noqa: E402
from PyQt6.QtCore import QCoreApplication, QEvent, QPoint, QRect, Qt  # noqa: E402
from PyQt6.QtGui import QFocusEvent  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402
from PyQt6.QtWidgets import (  # noqa: E402
    QApplication,
    QComboBox,
    QDialog,
    QLineEdit,
    QMenu,
    QPushButton,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from finet.ui import icons, motion, themes  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    suffix = f"  ({detail})" if detail else ""
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{suffix}")


def ripples(widget: QWidget) -> list[QWidget]:
    return [child for child in widget.findChildren(QWidget) if type(child).__name__ == "_Ripple"]


def test_theme_scope(app: QApplication) -> None:
    print("\n-- motion: only Modern-like animates --")
    themes.apply_theme(app, "Darkness")
    check("a classic theme has no motion", not motion.motion_enabled())
    themes.apply_theme(app, "Modern-like")
    check("Modern-like installs motion", motion.motion_enabled())
    check("Modern-like is the default theme", themes.DEFAULT_THEME == "Modern-like", themes.DEFAULT_THEME)


def test_tabs_and_underline(app: QApplication) -> None:
    print("\n-- motion: tabs fade and the underline glides --")
    host = QWidget()
    layout = QVBoxLayout(host)
    tabs = QTabWidget()
    first, second = QWidget(), QWidget()
    tabs.addTab(first, "one")
    tabs.addTab(second, "two")
    layout.addWidget(tabs)
    host.resize(420, 260)
    host.show()
    QTest.qWait(60)

    underline = getattr(tabs, "_finet_motion_underline", None)
    check("a tab underline is attached", underline is not None)
    check("the underline sits on the selected tab", underline is not None and underline.isVisible())
    first_rect = underline._line if underline is not None else None

    tabs.setCurrentIndex(1)
    check("the new page fades in", second.graphicsEffect() is not None)
    QTest.qWait(280)
    check("the page is opaque again", second.graphicsEffect() is None)
    check(
        "the underline moved to the second tab",
        underline is not None and underline._line != first_rect and underline._line.width() > 0,
        str(underline._line) if underline is not None else "",
    )
    check("the underline is the accent line height", underline is not None and underline._line.height() == 3)
    check(
        "the underline is a single overlay, not a moving widget",
        len([c for c in tabs.tabBar().children() if type(c).__name__ == "_TabUnderline"]) == 1,
    )
    tabs.setCurrentIndex(0)
    tabs.setCurrentIndex(1)
    tabs.setCurrentIndex(0)
    QTest.qWait(300)
    check(
        "rapid switching leaves the line on the current tab",
        abs(underline._line.x() - (tabs.tabBar().tabRect(0).x() + 6)) <= 1,
        str(underline._line),
    )
    host.close()


def test_button_ripple(app: QApplication) -> None:
    print("\n-- motion: buttons ripple under the pointer --")
    button = QPushButton("Send")
    button.resize(140, 40)
    button.show()
    QTest.qWait(30)
    QTest.mousePress(button, Qt.MouseButton.LeftButton)
    check("a press starts a ripple", bool(ripples(button)))
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
    QTest.qWait(500)
    check("the ripple removes itself", not ripples(button))
    button.close()


def test_button_hover(app: QApplication) -> None:
    print("\n-- motion: button hover eases in --")
    button = QPushButton("Hover")
    button.resize(140, 40)
    button.show()
    QTest.qWait(30)
    QApplication.sendEvent(button, QEvent(QEvent.Type.Enter))
    wash = getattr(button, "_finet_hover_wash", None)
    check("hover starts a highlight", wash is not None and wash.isVisible())
    QTest.qWait(150)
    check("the highlight fades in", wash is not None and wash._level > 0.9,
          str(wash._level if wash else None))
    QApplication.sendEvent(button, QEvent(QEvent.Type.Leave))
    QTest.qWait(230)
    check("leaving removes the highlight", getattr(button, "_finet_hover_wash", None) is None)
    button.close()


def test_keyboard_focus_ring(app: QApplication) -> None:
    print("\n-- motion: keyboard focus rings buttons --")
    button = QPushButton("Next")
    button.resize(140, 40)
    button.show()
    QTest.qWait(30)
    QApplication.sendEvent(
        button, QFocusEvent(QEvent.Type.FocusIn, Qt.FocusReason.MouseFocusReason)
    )
    check(
        "a mouse-focused button gets no ring",
        getattr(button, "_finet_focus_glow", None) is None,
    )
    QApplication.sendEvent(
        button, QFocusEvent(QEvent.Type.FocusOut, Qt.FocusReason.MouseFocusReason)
    )
    QApplication.sendEvent(
        button, QFocusEvent(QEvent.Type.FocusIn, Qt.FocusReason.TabFocusReason)
    )
    glow = getattr(button, "_finet_focus_glow", None)
    check("tab focus creates a ring", glow is not None and glow.isVisible())
    QTest.qWait(180)
    check("the ring fades in", glow is not None and glow._level > 0.9,
          str(glow._level if glow else None))
    QApplication.sendEvent(
        button, QFocusEvent(QEvent.Type.FocusOut, Qt.FocusReason.TabFocusReason)
    )
    QTest.qWait(220)
    check("leaving the button removes the ring", getattr(button, "_finet_focus_glow", None) is None)
    button.close()


def test_glide_scroll(app: QApplication) -> None:
    print("\n-- motion: a jump glides the transcript --")
    browser = QTextBrowser()
    for line in range(200):
        browser.append(f"line {line}")
    browser.resize(320, 180)
    browser.show()
    QTest.qWait(60)
    bar = browser.verticalScrollBar()
    bar.setValue(0)
    target = bar.maximum()
    check("the transcript is long enough to scroll", target > 0, str(target))
    motion.glide_scroll(bar, 0, target)
    QTest.qWait(70)
    middle = bar.value()
    check("the glide is under way", 0 < middle < target, str(middle))
    QTest.qWait(260)
    check("the glide reaches the anchor", bar.value() == target, str(bar.value()))
    browser.close()


def test_combo_popup_fade(app: QApplication) -> None:
    print("\n-- motion: drop-down lists fade in --")
    combo = QComboBox()
    combo.addItems(["one", "two"])
    combo.resize(200, 34)
    combo.show()
    QTest.qWait(30)
    popup = combo.view().window()
    popup.show()
    check("an opening drop-down starts transparent", popup.graphicsEffect() is not None)
    QTest.qWait(170)
    check("the drop-down finishes opaque", popup.graphicsEffect() is None)
    popup.hide()
    combo.close()


def test_dialog_fade(app: QApplication) -> None:
    print("\n-- motion: dialogs fade in --")
    dialog = QDialog()
    QVBoxLayout(dialog).addWidget(QPushButton("OK"))
    dialog.show()
    check("an opening dialog starts transparent", dialog.graphicsEffect() is not None)
    QTest.qWait(240)
    check("the dialog finishes opaque", dialog.graphicsEffect() is None)
    dialog.close()


def test_focus_ring(app: QApplication) -> None:
    print("\n-- motion: focused fields glow --")
    field = QLineEdit()
    field.resize(220, 38)
    field.show()
    QTest.qWait(30)
    QApplication.sendEvent(
        field, QFocusEvent(QEvent.Type.FocusIn, Qt.FocusReason.OtherFocusReason)
    )
    glow = getattr(field, "_finet_focus_glow", None)
    check("focus creates a ring", glow is not None and glow.isVisible())
    QTest.qWait(180)
    check("the ring fades in", glow is not None and glow._level > 0.9, str(glow._level if glow else None))
    QApplication.sendEvent(
        field, QFocusEvent(QEvent.Type.FocusOut, Qt.FocusReason.OtherFocusReason)
    )
    QTest.qWait(220)
    check("losing focus removes the ring", getattr(field, "_finet_focus_glow", None) is None)
    field.close()


def test_menu_fade(app: QApplication) -> None:
    print("\n-- motion: menus fade in --")
    menu = QMenu()
    menu.addAction("One")
    menu.popup(QPoint(20, 20))
    check("an opening menu starts transparent", menu.graphicsEffect() is not None)
    QTest.qWait(170)
    check("the menu finishes opaque", menu.graphicsEffect() is None)
    menu.close()


def test_pulse_dot(app: QApplication) -> None:
    print("\n-- motion: the link dot breathes while connecting --")
    dot = motion.PulseDot()
    dot.set_state("pending")
    dot.show()
    QTest.qWait(40)
    check("the dot is visible in Modern-like", dot.isVisible() and dot.width() > 0)
    check("the dot pulses while pending", dot.is_pulsing())
    dot.set_state("online")
    check("the dot stops once connected", not dot.is_pulsing())
    check("the dot stays visible when connected", dot.isVisible())

    themes.apply_theme(app, "Darkness")
    check("switching away removes the dot", not dot.isVisible() and dot.width() == 0)
    themes.apply_theme(app, "Modern-like")
    check("switching back restores the dot", dot.isVisible() and dot.width() > 0)
    dot.close()


def test_cleanup_on_classic_theme(app: QApplication) -> None:
    print("\n-- motion: a classic theme leaves no overlays --")
    host = QWidget()
    tabs = QTabWidget(host)
    tabs.addTab(QWidget(), "a")
    tabs.addTab(QWidget(), "b")
    host.show()
    QTest.qWait(50)
    button = QPushButton("Go", host)
    button.show()
    QTest.qWait(20)
    QApplication.sendEvent(button, QEvent(QEvent.Type.Enter))
    QTest.qWait(40)
    check("a hovered button has a highlight", getattr(button, "_finet_hover_wash", None) is not None)

    themes.apply_theme(app, "Darkness")
    check("motion is off again", not motion.motion_enabled())
    check("the underline is gone", getattr(tabs, "_finet_motion_underline", None) is None)
    check("the hover highlight is gone", getattr(button, "_finet_hover_wash", None) is None)
    QTest.mousePress(button, Qt.MouseButton.LeftButton)
    check("classic themes do not ripple", not ripples(button))
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
    host.close()


def test_deleted_tab_objects(app: QApplication) -> None:
    print("\n-- motion: deleted tab animations and overlays are harmless --")
    manager = motion._manager
    tabs = QTabWidget()
    tabs.addTab(QWidget(), "one")
    tabs.addTab(QWidget(), "two")
    tabs.show()
    app.processEvents()
    bar = tabs.tabBar()
    underline = tabs._finet_motion_underline
    line = underline._line
    sip.delete(underline._anim)
    check("the animation is actually deleted", sip.isdeleted(underline._anim))
    for target in (QRect(), QRect(10, 20, 40, 3)):
        for animate in (False, True):
            underline.slide_to(target, animate=animate)
    manager._sync_underline(bar)
    tabs.setCurrentIndex(1)
    check("a deleted animation leaves the underline untouched", underline._line == line)
    check("tab pages still fade with a deleted animation", tabs.currentWidget().graphicsEffect() is not None)

    sip.delete(underline)
    check("the stale underline wrapper remains attached", tabs._finet_motion_underline is underline)
    manager._sync_underline(bar)
    tabs.setCurrentIndex(0)
    tabs.hide()
    manager._sync_underline(bar)
    underline.slide_to(QRect(10, 20, 40, 3))
    check("deleted overlays survive sync, tab changes and direct slides", sip.isdeleted(underline))
    sip.delete(tabs)
    manager._sync_underline(bar)
    check("sync ignores a deleted tab bar", sip.isdeleted(bar))


def test_queued_underline_after_deletion(app: QApplication) -> None:
    print("\n-- motion: queued initial layout ignores deleted tabs --")
    manager = motion._manager
    tabs = QTabWidget()
    with patch.object(motion.QTimer, "singleShot") as timer:
        manager._queue_initial_underline(tabs)
    callback = timer.call_args.args[1]
    sip.delete(tabs)
    # Execute the exact queued closure directly so a regression reports a
    # Python failure rather than aborting inside Qt's callback dispatcher.
    with patch.object(manager, "_sync_underline") as sync:
        callback()
        check("queued layout never accesses deleted tabs", sip.isdeleted(tabs) and not sync.called)
    tabs = QTabWidget()
    manager._queue_initial_underline(tabs)
    sip.delete(tabs)
    app.processEvents()
    check("the real timer also survives tab deletion", sip.isdeleted(tabs))


def test_deleted_hover_and_focus(app: QApplication) -> None:
    print("\n-- motion: stale hover and focus references are safe --")
    manager = motion._manager
    for name, widget, attr, enter, leave in (
        ("hover", QPushButton(), "_finet_hover_wash", manager._hover_in, manager._hover_out),
        ("focus", QLineEdit(), "_finet_focus_glow", manager._focus_in, manager._focus_out),
    ):
        enter(widget)
        overlay = getattr(widget, attr)
        sip.delete(overlay._anim)
        enter(widget)
        leave(widget)
        check(f"{name} ignores a deleted animation", sip.isdeleted(overlay._anim))
        sip.delete(overlay)
        leave(widget)
        manager.eventFilter(widget, QEvent(QEvent.Type.Resize))
        enter(widget)
        replacement = getattr(widget, attr)
        check(f"{name} replaces a deleted overlay", replacement is not overlay and not sip.isdeleted(replacement))
        sip.delete(widget)
        replacement.fade_in()
        replacement.fade_out()
        replacement._remove()
        enter(widget)
        leave(widget)
        check(f"{name} callbacks ignore a deleted parent", sip.isdeleted(replacement))


def test_theme_switch_with_stale_objects(app: QApplication) -> None:
    print("\n-- motion: theme switches detach before deferred deletion --")
    host = QWidget()
    layout = QVBoxLayout(host)
    groups = []
    for _ in range(3):
        tabs = QTabWidget()
        tabs.addTab(QWidget(), "one")
        tabs.addTab(QWidget(), "two")
        layout.addWidget(tabs)
        groups.append(tabs)
    host.show()
    app.processEvents()
    old_manager = motion._manager
    underlines = [tabs._finet_motion_underline for tabs in groups]
    sip.delete(underlines[0])
    sip.delete(underlines[1]._anim)
    live_tabs, live_underline = groups[2], underlines[2]
    receiver_count = live_tabs.receivers(live_tabs.currentChanged)
    delete_later = live_underline.deleteLater
    detached = []

    def delete_after_detach() -> None:
        detached.append(
            not hasattr(live_tabs, "_finet_motion_underline")
            and not hasattr(live_tabs, "_finet_motion_watched")
            and live_tabs.receivers(live_tabs.currentChanged) == receiver_count - 1
        )
        delete_later()

    with patch.object(motion.QTimer, "singleShot") as timer:
        old_manager._queue_initial_underline(live_tabs)
    callback = timer.call_args.args[1]
    with patch.object(live_underline, "deleteLater", side_effect=delete_after_detach):
        themes.apply_theme(app, "Darkness")
    check("tab signal and attributes detach before deletion", detached == [True])
    check("shutdown clears even deleted underline references", all(
        not hasattr(tabs, "_finet_motion_underline") for tabs in groups
    ))
    callback()
    for tabs in groups:
        tabs.setCurrentIndex(1)
    check("classic tab changes do not restart motion", all(
        tabs.currentWidget().graphicsEffect() is None for tabs in groups
    ))

    # Re-enable before the previous manager/overlays are actually destroyed.
    themes.apply_theme(app, "Modern-like")
    replacements = [tabs._finet_motion_underline for tabs in groups]
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    callback()
    old_manager.shutdown()
    check("old manager and overlays are deleted safely", sip.isdeleted(old_manager) and all(
        sip.isdeleted(underline) for underline in underlines
    ))
    check("new underlines survive old deferred deletions", all(
        not sip.isdeleted(underline) for underline in replacements
    ))
    for tabs in groups:
        tabs.setCurrentIndex(0)
        motion._manager._sync_underline(tabs.tabBar())
    check("switching back restores functional underlines", all(
        underline.isVisible() and not underline._line.isEmpty() for underline in replacements
    ))
    sip.delete(host)


def test_modern_identity(app: QApplication) -> None:
    print("\n-- modern: own palette and own icon set --")
    themes.apply_theme(app, "Modern-like")
    sheet = themes.THEMES["Modern-like"]
    check("the shell commits to the cyan signal", "#22d3ee" in sheet)
    check("the ambient light is a radial one, not a linear band",
          "qradialgradient" in sheet and "qlineargradient" not in sheet)
    check("surfaces are separated by light hairlines", "rgba(255, 255, 255" in sheet)
    check("the flat shell colour reaches QWidget shells", "#FiShell" in sheet)
    shell = QWidget()
    shell.setObjectName("FiShell")
    shell.resize(300, 200)
    shell.show()
    QTest.qWait(60)
    corner = shell.grab().toImage().pixelColor(4, 4)
    # Dark ink, whatever the ambient gradient happens to do in that corner:
    # the check is "the sheet painted", not "the colour is exactly this".
    check("a shell window paints dark ink, not native white",
          corner.red() < 60 and corner.green() < 80 and corner.blue() < 90,
          corner.name())
    shell.close()
    sip.delete(shell)
    check("the old Telegram blue is gone", "#5288c1" not in sheet)
    check("motion follows the new accent", motion.ACCENT == "#22d3ee", motion.ACCENT)
    check("motion follows the new online green", motion.ONLINE == "#4ade80", motion.ONLINE)

    tab_keys = {
        "tab_t2t", "tab_bay", "tab_servers", "tab_fields", "tab_drop",
        "tab_connections", "tab_network", "tab_settings", "tab_profile_settings",
    }
    check("every tab has a glyph", tab_keys <= set(icons.TAB_ICON_BY_KEY))
    painted = 0
    for name in icons.ICONS:
        pm = icons.pixmap(name, icons.NEUTRAL, 24)
        img = pm.toImage()
        visible = any(
            img.pixelColor(x, y).alpha() > 0
            for y in range(img.height())
            for x in range(img.width())
        )
        if not pm.isNull() and visible:
            painted += 1
    check("every glyph renders to visible pixels", painted == len(icons.ICONS),
          f"{painted}/{len(icons.ICONS)}")
    check("the accent icon variant is non-null", not icons.icon("chat", icons.ACCENT, 18).isNull())


def test_underline_sheen(app: QApplication) -> None:
    print("\n-- modern: the selected underline carries a travelling sheen --")
    host = QWidget()
    tabs = QTabWidget(host)
    tabs.addTab(QWidget(), "one")
    tabs.addTab(QWidget(), "two")
    host.resize(420, 200)
    host.show()
    QTest.qWait(60)
    underline = tabs._finet_motion_underline
    check("the sheen loop exists", underline is not None and hasattr(underline, "_sheen"))
    check("the sheen runs while the line is visible",
          underline._sheen.state() == motion.QAbstractAnimation.State.Running)
    start = underline._sheen_phase
    QTest.qWait(400)
    check("the sheen advances over time", underline._sheen_phase != start,
          f"{start} -> {underline._sheen_phase}")
    themes.apply_theme(app, "Darkness")
    check("switching away stops the sheen",
          sip.isdeleted(underline) or underline._sheen.state() != motion.QAbstractAnimation.State.Running)
    themes.apply_theme(app, "Modern-like")
    host.close()


def test_glass_layer(app: QApplication) -> None:
    print(chr(10) + "-- glass: frosted surfaces, and the OS supplies the blur --")
    from finet.ui import glass as glass_mod
    from finet.ui import themes

    sheet = themes.THEMES["Modern-like"]
    check("the shell carries the ambient light the glass picks up",
          "qradialgradient" in sheet)
    check("the headline surfaces are translucent white, not painted panels",
          "rgba(255, 255, 255, 0.030)" in sheet)
    check("no opaque charcoal panel survives in the sheet",
          "background-color: #26282c" not in sheet
          and "background-color: #232428" not in sheet
          and "background-color: #1b1c1f" not in sheet)
    check("the backdrop capability is answered without raising",
          isinstance(glass_mod.supported(), bool))
    check("the DWM backdrop ids are the documented ones",
          glass_mod.DWMSBT_MAINWINDOW == 2 and glass_mod.DWMSBT_ACRYLIC == 3)

    check("the aurora is a handful of soft blobs, not a wallpaper",
          len(glass_mod.AURORA) >= 2 and all(len(entry) == 5 for entry in glass_mod.AURORA))

    window = QWidget()
    window.setObjectName("FiShell")
    window.resize(240, 140)
    window.show()
    app.processEvents()
    first = glass_mod.apply(window)
    check("asking for the backdrop returns an answer", isinstance(first, bool))
    check("asking twice is idempotent", glass_mod.apply(window) == first)
    glass_mod.release(window)
    glass_mod.reset()
    glass_mod.apply(window)
    check("releasing and re-applying a window is harmless", True)

    # The light behind the panels: without it the frosted sheets are just grey.
    backdrop = glass_mod.install_backdrop(window)
    check("the shell gets the aurora behind it", backdrop is not None)
    if backdrop is not None:
        check("it fills the window", backdrop.geometry() == window.rect(), str(backdrop.geometry()))
        check("it never takes the mouse",
              backdrop.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
        window.resize(320, 200)
        app.processEvents()
        check("it follows a resize", backdrop.geometry() == window.rect(), str(backdrop.geometry()))
        check("asking twice returns the same backdrop",
              glass_mod.install_backdrop(window) is backdrop)
    window.close()
    sip.delete(window)


def test_window_entrance_and_sheen(app: QApplication) -> None:
    print(chr(10) + "-- glass: the shell arrives softly and its app bar catches the light --")
    from PyQt6.QtWidgets import QFrame

    host = QWidget()
    bar = QFrame(host)
    bar.setObjectName("HubAppBar")
    bar.setGeometry(10, 10, 400, 40)
    host.resize(460, 120)
    host.show()
    app.processEvents()
    check("a main window fades in instead of cutting to the screen",
          host.graphicsEffect() is not None or getattr(host, "_finet_window_faded", False))
    sheen = getattr(bar, "_finet_sheen", None)
    check("the app bar gets its drifting highlight",
          sheen is not None and not sip.isdeleted(sheen))
    if sheen is not None and not sip.isdeleted(sheen):
        check("the highlight is actually moving",
              sheen._anim.state() == motion.QAbstractAnimation.State.Running)
        host.resize(520, 160)
        app.processEvents()
        check("the highlight follows the bar when the window resizes",
              sheen.width() == bar.width(), f"{sheen.width()} vs {bar.width()}")
        check("the highlight never swallows the mouse",
              sheen.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
        sheen._anim.stop()
    QTest.qWait(260)
    check("the entrance fade cleans itself up afterwards", host.graphicsEffect() is None)
    host.close()
    sip.delete(host)


def test_shutdown_clears_the_sheen(app: QApplication) -> None:
    print(chr(10) + "-- glass: a theme switch takes the highlight with it --")
    from PyQt6.QtWidgets import QFrame

    host = QWidget()
    bar = QFrame(host)
    bar.setObjectName("HubAppBar")
    host.resize(320, 90)
    host.show()
    app.processEvents()
    sheen = getattr(bar, "_finet_sheen", None)
    check("the sheen was installed", sheen is not None and not sip.isdeleted(sheen))
    if sheen is not None and not sip.isdeleted(sheen):
        themes.apply_theme(app, "Darkness")
        app.processEvents()
        check("switching to a classic theme removes the overlay",
              getattr(bar, "_finet_sheen", None) is None)
        check("and the highlight stops running", sip.isdeleted(sheen) or not sheen.isVisible())
        themes.apply_theme(app, "Modern-like")
    host.close()
    sip.delete(host)


def test_frosted_lists(app: QApplication) -> None:
    print(chr(10) + "-- glass: the big lists are frosted only in Modern-like --")
    from PyQt6.QtWidgets import QListWidget

    from finet.ui import dsstyle

    widget = QListWidget()
    widget.setObjectName("dsList")
    themes.apply_theme(app, "Modern-like")
    dsstyle.style_list(widget)
    frosted = widget.styleSheet()
    check("Modern-like frosts the list", "rgba(255, 255, 255, 0.025)" in frosted)
    check("and keeps the accent for the selection", "#22d3ee" in frosted)

    themes.apply_theme(app, "Darkness")
    check("a classic theme gets the opaque sheet back",
          "rgba(255, 255, 255, 0.025)" not in widget.styleSheet()
          and widget.styleSheet() == dsstyle.DS_LIST_QSS)
    themes.apply_theme(app, "Modern-like")
    check("and the switch back frosts it again",
          "rgba(255, 255, 255, 0.025)" in widget.styleSheet())
    unittest_free_delete(widget)


def unittest_free_delete(widget) -> None:
    widget.deleteLater()
    QApplication.instance().processEvents()



def main() -> int:
    app = QApplication.instance() or QApplication([])
    test_theme_scope(app)
    test_tabs_and_underline(app)
    test_button_ripple(app)
    test_button_hover(app)
    test_keyboard_focus_ring(app)
    test_glide_scroll(app)
    test_combo_popup_fade(app)
    test_dialog_fade(app)
    test_focus_ring(app)
    test_menu_fade(app)
    test_pulse_dot(app)
    test_deleted_tab_objects(app)
    test_queued_underline_after_deletion(app)
    test_deleted_hover_and_focus(app)
    test_theme_switch_with_stale_objects(app)
    test_modern_identity(app)
    test_glass_layer(app)
    test_window_entrance_and_sheen(app)
    test_shutdown_clears_the_sheen(app)
    test_frosted_lists(app)
    test_underline_sheen(app)
    test_cleanup_on_classic_theme(app)
    passed = sum(1 for _, ok in checks if ok)
    print(f"\n{passed}/{len(checks)} checks passed")
    if passed != len(checks):
        print("FAILED:")
        for label, ok in checks:
            if not ok:
                print(f"  - {label}")
        print("RESULT: FAIL")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
