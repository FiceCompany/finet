"""Chinatown: a lacquered burgundy theme with its own icon hand.

The theme is not just another palette: it has its own navigation family (thin
curves whose junctions are solid amber dew-drops), its own drawer of composer
glyphs, a carved sidebar and a warm emoji popup.  These checks pin the things a
later restyle could silently drop:

  * the theme is offered by both registries and resolves through its aliases;
  * it is a dark theme with its own helper, and not Dark10's or Modern-like;
  * every tab and composer action has a Chinatown glyph that actually paints;
  * the navigation switches to it, and away from it, cleanly;
  * the composer turns into the lacquer pill with amber send bead;
  * the sidebar and avatar helpers follow the theme.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_chinatown_theme.py
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from PyQt6.QtCore import Qt  # noqa: E402
from PyQt6.QtGui import QImage, QPainter  # noqa: E402
from PyQt6.QtWidgets import QApplication, QLineEdit, QTabWidget, QWidget  # noqa: E402

from finet.core.config import THEMES as CONFIG_THEMES  # noqa: E402
from finet.ui import dsstyle, emoji_pack, glass, icons, motion, themes  # noqa: E402
from finet.ui.composer import ACTION_SPECS, Composer  # noqa: E402
from finet.ui.hub import MainHub  # noqa: E402
from finet.ui.motion import PulseDot  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    suffix = f"  ({detail})" if detail else ""
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{suffix}")


def app() -> QApplication:
    return QApplication.instance() or QApplication([])


def coverage(icon) -> int:
    image = icon.pixmap(18, 18).toImage()
    return sum(
        1
        for y in range(image.height())
        for x in range(image.width())
        if image.pixelColor(x, y).alpha() > 0
    )


def test_registry() -> None:
    print("\n-- Chinatown is a first-class built-in theme --")
    qss = themes.THEMES["Chinatown"]
    check("both registries offer Chinatown",
          tuple(CONFIG_THEMES) == themes.THEME_NAMES
          and "Chinatown" in themes.THEME_NAMES and "Chinatown" in CONFIG_THEMES,
          str(CONFIG_THEMES))
    for needle, what in (
        ("#140D0E", "the near-black burgundy canvas"),
        ("#231618", "the smoked chestnut panels"),
        ("#E89B3C", "the amber action light"),
        ("#F2A6B3", "the sakura secondary accent"),
        ("#F5EBE1", "the rice-paper text"),
        ("#A68E80", "the sand-bronze muted ink"),
        ("#4A332D", "the bronze hairline"),
        ("#52B788", "the warm jade online state"),
    ):
        check(f"the sheet carries {what}", needle in qss)
    check("the sheet is a real theme, not a stub", len(qss.strip()) > 2000, str(len(qss)))
    check("Chinatown has its own helper and aliases",
          themes.is_chinatown_theme("Chinatown")
          and themes.is_chinatown_theme("China Town")
          and themes.is_chinatown_theme("China")
          and not themes.is_chinatown_theme("Dark10's")
          and not themes.is_chinatown_theme("Modern-like"))
    check("Chinatown belongs to the dark set, but not to Dark10's",
          themes.is_dark_theme("Chinatown")
          and not themes.is_dark10_theme("Chinatown")
          and themes.normalize_theme("China") == "Chinatown")
    check("the theme name cannot be reused by a custom theme",
          themes.is_builtin_theme_name("Chinatown")
          and themes.is_builtin_theme_name("China Town"))


def test_icons() -> None:
    print("\n-- the lacquer icon family --")
    keys = list(icons.TAB_ICON_BY_KEY)
    check("every tab has a dedicated Chinatown glyph",
          set(keys) <= set(icons.CHINATOWN_TAB_ICON_BY_KEY)
          and all(glyph in icons.CHINATOWN_ICONS
                  for glyph in icons.CHINATOWN_TAB_ICON_BY_KEY.values()))
    check("every composer action has a Chinatown glyph",
          all(glyph in icons.CHINATOWN_ICONS for glyph, _key in ACTION_SPECS.values()))
    check("the send bead has its own arrow",
          "send" in icons.CHINATOWN_ICONS)

    painted = 0
    for name in icons.CHINATOWN_ICONS:
        pix = icons.chinatown_pixmap(name, "#F5B041", 24)
        image = pix.toImage()
        visible = sum(
            1
            for y in range(image.height())
            for x in range(image.width())
            if image.pixelColor(x, y).alpha() > 0
        )
        if not pix.isNull() and visible >= 40:
            painted += 1
    check("every Chinatown glyph renders as a visible drawing",
          painted == len(icons.CHINATOWN_ICONS),
          f"{painted}/{len(icons.CHINATOWN_ICONS)}")

    modern = icons.pixmap(icons.TAB_ICON_BY_KEY["tab_t2t"], "#F5B041", 24)
    china = icons.chinatown_pixmap(icons.CHINATOWN_TAB_ICON_BY_KEY["tab_t2t"], "#F5B041", 24)
    check("the family is its own drawing, not a recoloured Modern-like glyph",
          modern.toImage() != china.toImage())

    tabs = QTabWidget()
    stub = SimpleNamespace(account=SimpleNamespace(theme="Chinatown"), tabs=tabs)
    pairs = []
    for index, key in enumerate(keys):
        page = QWidget()
        tabs.addTab(page, key)
        pairs.append((page, key))
    stub._tab_pairs = lambda: tuple(pairs)
    try:
        MainHub._apply_tab_icons(stub)
        china_icons = [tabs.tabIcon(i) for i in range(tabs.count())]
        check("Chinatown paints an icon on every navigation tab",
              all(not icon.isNull() for icon in china_icons))
        check("the selected tab is the amber one",
              coverage(tabs.tabIcon(0)) > 0
              and tabs.tabIcon(0).pixmap(18, 18).toImage()
              != tabs.tabIcon(1).pixmap(18, 18).toImage())

        stub.account.theme = "Dark10's"
        MainHub._apply_tab_icons(stub)
        dark = [tabs.tabIcon(i) for i in range(tabs.count())]
        check("Dark10's still paints its own solid family",
              all(not icon.isNull() for icon in dark))

        stub.account.theme = "Darkness"
        MainHub._apply_tab_icons(stub)
        check("a classic theme still clears the custom navigation icons",
              all(tabs.tabIcon(i).isNull() for i in range(tabs.count())))
    finally:
        tabs.deleteLater()


def test_composer() -> None:
    print("\n-- the lacquer composer --")
    application = app()
    previous = themes.current_theme() or themes.DEFAULT_THEME
    composer = None
    try:
        themes.apply_theme(application, "Chinatown", "", custom_theme=None)
        composer = Composer(
            QLineEdit(),
            actions=("attach", "photo", "video", "gif", "emoji", "voice", "call"),
        )
        buttons = list(composer.actions.values())
        check("Chinatown selects its own presentation",
              composer._presentation_mode() == "china", composer._presentation_mode())
        check("every attachment is a Chinatown dew-drop button",
              all(button.china and not button.solid and not button.icon().isNull()
                  for button in buttons))
        check("the send control is the round amber bead",
              composer.btn_send.compact
              and composer.btn_send.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly
              and not composer.btn_send.icon().isNull())
        check("the lacquer pill uses the warm sheet",
              "E89B3C" in composer.styleSheet() and "#2E1D1F" in composer.styleSheet(),
              composer.styleSheet()[:60].replace("\n", " "))

        themes.apply_theme(application, "Modern-like", "", custom_theme=None)
        composer.sync_theme()
        check("Modern-like still returns to the thin glass family",
              all(not button.china and not button.solid for button in buttons)
              and composer.btn_send.compact)

        themes.apply_theme(application, "Darkness", "", custom_theme=None)
        composer.sync_theme()
        check("a classic theme still returns to the word buttons",
              all(button.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonTextOnly
                  and button.icon().isNull() for button in buttons)
              and not composer.btn_send.compact)
    finally:
        if composer is not None:
            composer.deleteLater()
        themes.apply_theme(application, previous, "", custom_theme=None)


def test_side_surfaces() -> None:
    print("\n-- sidebar, avatars and emoji popup --")
    application = app()
    previous = themes.current_theme() or themes.DEFAULT_THEME
    picker = None
    try:
        themes.apply_theme(application, "Chinatown", "", custom_theme=None)
        sheet = dsstyle.list_qss()
        check("the sidebar is carved from smoked chestnut",
              "#231618" in sheet and "#E89B3C" in sheet and "#A68E80" in sheet,
              sheet[:60].replace("\n", " "))
        check("Chinatown shows avatars as lacquer plaques",
              themes.avatars_enabled()
              and not dsstyle.member_icon("", "Alice").isNull())
        picker = emoji_pack.EmojiPicker(None)
        picker_sheet = picker.styleSheet()
        check("the emoji popup is warm, not graphite or white",
              "#231618" in picker_sheet and "#4A332D" in picker_sheet,
              picker_sheet[:60].replace("\n", " "))
    finally:
        if picker is not None:
            picker.deleteLater()
        themes.apply_theme(application, previous, "", custom_theme=None)


def test_flora() -> None:
    print("\n-- the lower-right bouquet --")
    app()
    image = QImage(640, 480, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        glass._paint_chinatown_flora(painter, image.width(), image.height())
    finally:
        painter.end()
    strongest = max(
        (
            image.pixelColor(x, y)
            for y in range(140, image.height(), 4)
            for x in range(280, image.width(), 4)
        ),
        key=lambda colour: colour.alpha(),
    )
    check(
        "the corner grows a faint rose-and-amber bouquet",
        strongest.alpha() >= 20 and strongest.red() > strongest.blue(),
        f"{strongest.name()} a={strongest.alpha()}",
    )
    check("the bouquet leaves the upper-left alone", image.pixelColor(24, 24).alpha() == 0)


def test_backdrop() -> None:
    print("\n-- the lacquer backdrop --")
    application = app()
    previous = themes.current_theme() or themes.DEFAULT_THEME
    shell = None
    try:
        themes.apply_theme(application, "Chinatown", "", custom_theme=None)
        shell = QWidget()
        shell.setObjectName("FiShell")
        shell.resize(520, 360)
        shell.show()
        application.processEvents()
        backdrop = glass.install_backdrop(shell)
        check("the lacquered shell gets its light layer", backdrop is not None)
        if backdrop is not None:
            application.processEvents()
            image = backdrop.grab().toImage()
            sample = image.pixelColor(int(image.width() * 0.18), max(2, int(image.height() * 0.03)))
            check("the upper-left carries amber lantern light",
                  sample.alpha() > 0 and sample.red() > sample.blue() + 10,
                  f"{sample.name()} a={sample.alpha()}")
        themes.apply_theme(application, "Darkness", "", custom_theme=None)
        if backdrop is not None:
            backdrop.update()
            application.processEvents()
            image = backdrop.grab().toImage()
            check("a classic theme leaves the layer empty",
                  image.pixelColor(image.width() // 2, image.height() // 2).alpha() == 0)
    finally:
        if shell is not None:
            shell.close()
            shell.deleteLater()
        themes.apply_theme(application, previous, "", custom_theme=None)


def test_signal_dot() -> None:
    print("\n-- the link-state bead --")
    application = app()
    previous = themes.current_theme() or themes.DEFAULT_THEME
    dot = None
    try:
        themes.apply_theme(application, "Chinatown", "", custom_theme=None)
        dot = PulseDot()
        check("Chinatown shows the link bead without web motion",
              dot.width() == 12 and not motion.motion_enabled())
        dot.set_state("online")
        dot.show()
        application.processEvents()
        image = dot.grab().toImage()
        centre = image.pixelColor(image.width() // 2, image.height() // 2)
        check("a live link is warm jade",
              centre.green() > centre.red() and centre.green() > centre.blue(),
              centre.name())
        dot.set_state("pending")
        application.processEvents()
        image = dot.grab().toImage()
        centre = image.pixelColor(image.width() // 2, image.height() // 2)
        check("searching is amber and pulses",
              dot.is_pulsing() and centre.red() > centre.green() > centre.blue(),
              centre.name())
        themes.apply_theme(application, "Darkness", "", custom_theme=None)
        dot.sync_theme()
        check("a classic theme hides the bead again",
              dot.width() == 0 and not dot.is_pulsing())
    finally:
        if dot is not None:
            dot.close()
            dot.deleteLater()
        themes.apply_theme(application, previous, "", custom_theme=None)


def main() -> int:
    # Hold the instance for the whole run: a temporary QApplication would be
    # collected before the pixmap checks and Qt would abort inside QPixmap.
    application = app()  # noqa: F841 - keeps the instance alive
    test_registry()
    test_icons()
    test_composer()
    test_side_surfaces()
    test_flora()
    test_backdrop()
    test_signal_dot()
    failed = [label for label, passed in checks if not passed]
    print()
    if failed:
        print(f"FAILED {len(failed)} of {len(checks)} checks:")
        for label in failed:
            print(f"  - {label}")
        return 1
    print(f"{len(checks)}/{len(checks)} checks passed")
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
